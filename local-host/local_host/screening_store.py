"""Encrypted durable screening state for the local single-user workspace."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from contextlib import contextmanager, closing
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet


def mailbox_scope(account: dict[str, Any]) -> str:
    """Identity is independent of the current application password."""
    fields = (
        account["email_address"].strip().casefold(),
        account["imap_host"].strip().casefold(),
        account["imap_port"],
    )
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def cache_identity(account: dict[str, Any]) -> str:
    """Existing raw mail keys predate account bindings. New bindings use endpoint scope."""
    if account.get("cache_scope"):
        return str(account["cache_scope"])
    return str(account["email_address"])


def valid_mailbox(account: dict[str, Any]) -> bool:
    email = account.get("email_address")
    host = account.get("imap_host")
    port = account.get("imap_port")
    return (
        isinstance(email, str)
        and bool(email.strip())
        and isinstance(host, str)
        and bool(host.strip())
        and type(port) is int
        and 1 <= port <= 65535
    )


def owns_job(account: dict[str, Any], job: dict[str, Any]) -> bool:
    return (
        valid_mailbox(account)
        and account["email_address"].strip().casefold()
        == str(job.get("account_email", "")).strip().casefold()
        and job.get("account_scope") == mailbox_scope(account)
    )


class ScreeningStore:
    def __init__(self, path: Path, encryption_secret: str) -> None:
        self.path = path
        self.cipher = Fernet(
            base64.urlsafe_b64encode(
                hashlib.sha256(encryption_secret.encode()).digest()
            )
        )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # sqlite's own context commits but leaves the file open until GC.
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            yield db

    def initialize(self) -> None:
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS screening_config (key TEXT PRIMARY KEY, payload BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS screening_jobs (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS screening_login_nonces (
                    nonce TEXT PRIMARY KEY, expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS screening_message_cache (
                    cache_key TEXT PRIMARY KEY, payload BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS screening_mail_outbox (
                    id TEXT PRIMARY KEY, updated_at TEXT NOT NULL, payload BLOB NOT NULL
                );
            """)

    def encode(self, value: Any) -> bytes:
        return self.cipher.encrypt(json.dumps(value, ensure_ascii=False).encode())

    def decode(self, value: bytes) -> Any:
        return json.loads(self.cipher.decrypt(value))

    def config(self, key: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM screening_config WHERE key=?", (key,)
            ).fetchone()
        return self.decode(row[0]) if row else None

    def set_config(self, key: str, value: dict[str, Any]) -> None:
        self.update_configs({key: value})

    def set_config_if(
        self,
        key: str,
        value: dict[str, Any],
        current: Callable[[dict[str, Any] | None], bool],
    ) -> bool:
        """Check the decrypted state while holding the same SQLite write lock as the save."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM screening_config WHERE key=?", (key,)
            ).fetchone()
            if not current(self.decode(row[0]) if row else None):
                return False
            db.execute(
                "INSERT OR REPLACE INTO screening_config VALUES (?,?)",
                (key, self.encode(value)),
            )
            return True

    def update_configs(self, changes: dict[str, dict[str, Any] | None]) -> None:
        """Move the current conversation and its history in one transaction."""
        with self.connect() as db:
            for key, value in changes.items():
                if value is None:
                    db.execute("DELETE FROM screening_config WHERE key=?", (key,))
                else:
                    db.execute(
                        "INSERT OR REPLACE INTO screening_config VALUES (?,?)",
                        (key, self.encode(value)),
                    )

    def configs_with_prefix(self, prefix: str) -> list[tuple[str, dict[str, Any]]]:
        """Return decrypted config values whose keys start with ``prefix``."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT key, payload FROM screening_config "
                "WHERE substr(key, 1, ?) = ? ORDER BY key",
                (len(prefix), prefix),
            ).fetchall()
        return [(str(row["key"]), self.decode(row["payload"])) for row in rows]

    def outbox_get(self, record_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM screening_mail_outbox WHERE id=?", (record_id,)
            ).fetchone()
        return self.decode(row[0]) if row else None

    def outbox_list(self, limit: int = 100) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(limit, 100))
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM screening_mail_outbox "
                "ORDER BY updated_at DESC, id DESC LIMIT ?",
                (bounded_limit,),
            ).fetchall()
        return [self.decode(row[0]) for row in rows]

    def outbox_iter(self) -> Iterator[dict[str, Any]]:
        """Filter encrypted records before limiting a mailbox, one payload at a time."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM screening_mail_outbox ORDER BY updated_at DESC, id DESC"
            )
            for row in rows:
                yield self.decode(row[0])

    def outbox_all(self) -> list[dict[str, Any]]:
        return list(self.outbox_iter())

    def outbox_insert(self, record: dict[str, Any]) -> bool:
        """Insert an outbox row once, preserving deterministic legacy imports."""
        with self.connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO screening_mail_outbox VALUES (?,?,?)",
                (record["id"], record["updated_at"], self.encode(record)),
            )
        return cursor.rowcount == 1

    def outbox_save(self, record: dict[str, Any]) -> None:
        with self.connect() as db:
            cursor = db.execute(
                "UPDATE screening_mail_outbox SET updated_at=?, payload=? WHERE id=?",
                (record["updated_at"], self.encode(record), record["id"]),
            )
            if cursor.rowcount != 1:
                raise KeyError("mail_outbox_record_not_found")

    def insert_job(self, job: dict[str, Any]) -> bool:
        """Claim a stable request key once, even across concurrent workbench processes."""
        with self.connect() as db:
            cursor = db.execute(
                "INSERT INTO screening_jobs VALUES (?,?,?) ON CONFLICT(id) DO NOTHING",
                (job["id"], job["created_at"], self.encode(job)),
            )
            return cursor.rowcount == 1

    def save_job(self, job: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO screening_jobs VALUES (?,?,?)",
                (job["id"], job["created_at"], self.encode(job)),
            )

    def job(self, job_id: str) -> dict[str, Any] | None:
        account = self.config("account") or {}
        value = self._stored_job(job_id)
        return value if value and owns_job(account, value) else None

    def _stored_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM screening_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return self.decode(row[0]) if row else None

    def legacy_forward_scope(self, record: dict[str, Any]) -> str | None:
        """Use only the original scoped job as evidence, never the active login."""
        job_id = record.get("source_job_id")
        if record.get("kind") != "forward" or not isinstance(job_id, str) or not job_id:
            return None
        job = self._stored_job(job_id)
        if not job or not job.get("account_scope"):
            return None
        if str(job.get("account_email", "")).casefold() != record["sender"].casefold():
            return None
        results = {
            row["id"]
            for row in job.get("results", [])
            if isinstance(row, dict) and isinstance(row.get("id"), str)
        }
        sources = record.get("source_result_ids")
        if (
            not isinstance(sources, list)
            or not sources
            or not all(isinstance(item, str) and item in results for item in sources)
        ):
            return None
        return str(job["account_scope"])

    def legacy_inventory(self) -> Iterator[tuple[str, str, str]]:
        """Offline recovery metadata only. No subject, body or recipient data."""
        account = self.config("account") or {}
        email = str(account.get("email_address", "")).casefold()
        for record in self.outbox_iter():
            if "account_scope" not in record and record["sender"].casefold() == email:
                yield "outbox", record["id"], record["created_at"]
        with self.connect() as db:
            for row in db.execute("SELECT payload FROM screening_jobs"):
                job = self.decode(row[0])
                if (
                    "account_scope" not in job
                    and job["account_email"].casefold() == email
                ):
                    yield "job", job["id"], job["created_at"]

    def restore_legacy(
        self,
        kind: str,
        record_id: str,
        *,
        email_address: str,
        imap_host: str,
        imap_port: int,
    ) -> None:
        """Offline only. The operator must independently verify this exact record."""
        expected = dict(
            email_address=email_address, imap_host=imap_host, imap_port=imap_port
        )
        current = self.config("account") or {}
        if (
            not valid_mailbox(current)
            or not current.get("credential_ref")
            or not valid_mailbox(expected)
            or mailbox_scope(current) != mailbox_scope(expected)
        ):
            raise ValueError("screening_account_changed")
        if kind == "outbox":
            record = self.outbox_get(record_id)
            owner = "sender"
        elif kind == "job":
            record = self._stored_job(record_id)
            owner = "account_email"
        else:
            raise ValueError("legacy_kind_invalid")
        if (
            not record
            or "account_scope" in record
            or record[owner].casefold() != email_address.strip().casefold()
        ):
            raise ValueError("legacy_record_unavailable")
        record["account_scope"] = mailbox_scope(expected)
        if kind == "outbox":
            if self.legacy_forward_scope(record) not in {None, record["account_scope"]}:
                raise ValueError("screening_account_changed")
            self.outbox_save(record)
        else:
            self.save_job(record)

    def jobs(self) -> list[dict[str, Any]]:
        account = self.config("account") or {}
        items = []
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM screening_jobs ORDER BY created_at DESC"
            )
            for row in rows:
                job = self.decode(row[0])
                if owns_job(account, job):
                    items.append(job)
                    if len(items) == 100:
                        break
        return items

    def recover(self) -> None:
        for job in self.jobs():
            if job["status"] in {"queued", "running"}:
                job.update(status="interrupted", error_code="service_restarted")
                self.save_job(job)

    def use_nonce(self, nonce: str, expires_at: float) -> bool:
        with self.connect() as db:
            db.execute(
                "DELETE FROM screening_login_nonces WHERE expires_at<?",
                (datetime.now(UTC).timestamp(),),
            )
            try:
                db.execute(
                    "INSERT INTO screening_login_nonces VALUES (?,?)",
                    (nonce, expires_at),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def cached(self, key: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM screening_message_cache WHERE cache_key=?", (key,)
            ).fetchone()
        return self.decode(row[0]) if row else None

    def cache(self, key: str, value: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO screening_message_cache VALUES (?,?)",
                (key, self.encode(value)),
            )
