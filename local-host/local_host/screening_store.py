"""Encrypted durable screening state for the local single-user workspace."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet


class ScreeningStore:
    def __init__(self, path: Path, encryption_secret: str) -> None:
        self.path = path
        self.cipher = Fernet(
            base64.urlsafe_b64encode(
                hashlib.sha256(encryption_secret.encode()).digest()
            )
        )

    def connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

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

    def outbox_all(self) -> list[dict[str, Any]]:
        """Read all encrypted records for deduplication and startup recovery."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM screening_mail_outbox ORDER BY updated_at DESC, id DESC"
            ).fetchall()
        return [self.decode(row[0]) for row in rows]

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

    def save_job(self, job: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO screening_jobs VALUES (?,?,?)",
                (job["id"], job["created_at"], self.encode(job)),
            )

    def job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM screening_jobs WHERE id=?", (job_id,)
            ).fetchone()
        return self.decode(row[0]) if row else None

    def jobs(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT payload FROM screening_jobs ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        return [self.decode(r[0]) for r in rows]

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
