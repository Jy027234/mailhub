"""Encrypted project evidence and decisions, partitioned by dedicated account."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from local_host.resume_screening import cache_key
from local_host.screening_store import ScreeningStore


class ProjectError(Exception):
    def __init__(self, code: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


class ProjectStore:
    def __init__(self, data: ScreeningStore) -> None:
        self.data = data

    def initialize(self) -> None:
        with self.data.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS project_mail (
                    seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, validity TEXT NOT NULL,
                    uid INTEGER NOT NULL, project TEXT NOT NULL, state TEXT NOT NULL,
                    fingerprint TEXT, internet_id TEXT, metadata BLOB NOT NULL, original BLOB,
                    UNIQUE(scope, validity, uid)
                );
                CREATE INDEX IF NOT EXISTS project_by_internet ON project_mail(scope, internet_id);
                CREATE UNIQUE INDEX IF NOT EXISTS project_once
                  ON project_mail(scope, fingerprint) WHERE fingerprint IS NOT NULL;
                CREATE TABLE IF NOT EXISTS project_changes (
                    id TEXT PRIMARY KEY, seq INTEGER NOT NULL, scope TEXT NOT NULL,
                    project TEXT NOT NULL, payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS changes_by_project
                  ON project_changes(scope, project, seq);
                CREATE TABLE IF NOT EXISTS project_activity (
                    position INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL, project TEXT NOT NULL,
                    approved INTEGER NOT NULL, payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS activity_by_project
                  ON project_activity(scope,project,position);
                CREATE TABLE IF NOT EXISTS project_reply_drafts (
                    change_id TEXT PRIMARY KEY, scope TEXT NOT NULL, project TEXT NOT NULL,
                    payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS replies_by_project
                  ON project_reply_drafts(scope,project);
                CREATE TABLE IF NOT EXISTS project_reply_evidence (
                    evidence_key TEXT PRIMARY KEY, change_id TEXT NOT NULL UNIQUE
                );
            """)
            # Index earlier encrypted receipts too, without exposing OPS IDs.
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT change_id,payload FROM project_reply_drafts d
                   WHERE NOT EXISTS (SELECT 1 FROM project_reply_evidence e
                                     WHERE e.change_id=d.change_id)"""
            )
            for change_id, payload in rows:
                proof = self.data.decode(payload)["proof"]
                db.execute(
                    "INSERT OR IGNORE INTO project_reply_evidence VALUES (?,?)",
                    (cache_key("reply-evidence", proof["evidence_id"]), change_id),
                )

    def registered(self, scope: str, validity: str) -> set[int]:
        with self.data.connect() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT uid FROM project_mail WHERE scope=? AND validity=?",
                    (scope, validity),
                )
            }

    def _events(
        self, db: Any, scope: str, project: str, *, check_source: bool = False
    ) -> list[dict[str, Any]]:
        # UID order, not processing time, controls which historical changes may
        # supersede an approved plan. A mailbox reset starts a separate epoch.
        rows = db.execute(
            """SELECT c.payload,m.uid,epoch.first_seq,
                      m.project=c.project AND m.state='processed' AND m.original IS NOT NULL
               FROM project_changes c
               JOIN project_mail m ON m.seq=c.seq AND m.scope=c.scope
               JOIN (SELECT validity,min(seq) AS first_seq FROM project_mail
                     WHERE scope=? GROUP BY validity) epoch ON epoch.validity=m.validity
               WHERE c.scope=? AND c.project=? ORDER BY epoch.first_seq,m.uid,c.rowid""",
            (scope, scope, project),
        )
        return [
            {
                **self.data.decode(row[0]),
                "sequence": [row[2], row[1]],
                **({"verified_source": bool(row[3])} if check_source else {}),
            }
            for row in rows
        ]

    def events(self, scope: str, project: str) -> list[dict[str, Any]]:
        with self.data.connect() as db:
            return self._events(db, scope, project)

    def recent(self, scope: str, project: str) -> list[dict[str, Any]]:
        # Do not decrypt the entire project for each new message in a backfill.
        result = []
        with self.data.connect() as db:
            for row in db.execute(
                "SELECT payload FROM project_changes WHERE scope=? AND project=? "
                "ORDER BY seq DESC,rowid DESC",
                (scope, project),
            ):
                event = self.data.decode(row[0])
                if event["status"] in {"approved", "pending"}:
                    result.append(event)
                if len(result) == 8:
                    break
        return result[::-1]

    def references(self, scope: str, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        with self.data.connect() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT project FROM project_mail WHERE scope=? AND project!='' "
                    "AND internet_id IN (" + ",".join("?" for _ in ids) + ")",
                    (scope, *ids),
                )
            }

    def existing(self, scope: str, fingerprint: str) -> int | None:
        with self.data.connect() as db:
            row = db.execute(
                "SELECT seq FROM project_mail WHERE scope=? AND fingerprint=?",
                (scope, fingerprint),
            ).fetchone()
        return row[0] if row else None

    def save(
        self,
        scope: str,
        validity: str,
        uid: int,
        state: str,
        metadata: dict[str, Any],
        *,
        project: str = "",
        raw: bytes | None = None,
        fingerprint: str | None = None,
        internet_id: str | None = None,
        changes: list[dict[str, Any]] | None = None,
    ) -> None:
        # A crash before cursor advancement only replays this delivery.
        with self.data.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT seq,state FROM project_mail WHERE scope=? AND validity=? AND uid=?",
                (scope, validity, uid),
            ).fetchone()
            if row and row["state"] not in {"retry", "unassigned"}:
                return
            original = self.data.cipher.encrypt(raw) if raw else None
            db.execute(
                """INSERT INTO project_mail
                   (scope,validity,uid,project,state,fingerprint,internet_id,metadata,original)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(scope,validity,uid) DO UPDATE SET project=excluded.project,
                   state=excluded.state,fingerprint=excluded.fingerprint,
                   internet_id=excluded.internet_id,metadata=excluded.metadata,original=excluded.original""",
                (
                    scope,
                    validity,
                    uid,
                    project,
                    state,
                    fingerprint,
                    internet_id,
                    self.data.encode(metadata),
                    original,
                ),
            )
            seq = db.execute(
                "SELECT seq FROM project_mail WHERE scope=? AND validity=? AND uid=?",
                (scope, validity, uid),
            ).fetchone()[0]
            for change in changes or []:
                event = {
                    **change,
                    "id": uuid4().hex,
                    "source": str(seq),
                    "subject": metadata["subject"],
                    "sender": metadata["sender"],
                    "date": metadata["date"],
                    "status": "pending",
                    "created_at": datetime.now(UTC).isoformat(),
                }
                db.execute(
                    "INSERT INTO project_changes VALUES (?,?,?,?,?)",
                    (
                        event["id"],
                        seq,
                        scope,
                        project,
                        self.data.encode(event),
                    ),
                )
                self._append_activity(db, scope, project, event)

    def _append_activity(
        self, db: Any, scope: str, project: str, event: dict[str, Any]
    ) -> None:
        # Same transaction as the change. No body, address, quote or attachment.
        payload = dict(
            change=event["id"],
            status=event["status"],
            kind=event["kind"],
            at=event.get("reviewed_at", event["created_at"]),
            actor=event.get("reviewed_by"),
        )
        db.execute(
            "INSERT INTO project_activity(scope,project,approved,payload) VALUES(?,?,?,?)",
            (
                scope,
                project,
                int(event["status"] == "approved"),
                self.data.encode(payload),
            ),
        )

    def activity(
        self, scope: str, project: str, after: int, limit: int, reviewer: bool
    ) -> dict[str, Any]:
        with self.data.connect() as db:
            rows = db.execute(
                "SELECT position,payload FROM project_activity WHERE scope=? AND project=? "
                "AND position>? AND (approved=1 OR ?=1) ORDER BY position LIMIT ?",
                (scope, project, after, int(reviewer), limit + 1),
            ).fetchall()
        items = []
        for pos, encrypted in rows[:limit]:
            item = self.data.decode(encrypted)
            if not reviewer:
                item.pop("actor", None)
                item.pop("change", None)
            items.append(dict(cursor=pos, **item))
        return dict(
            items=items,
            next_cursor=items[-1]["cursor"] if items else after,
            has_more=len(rows) > limit,
        )

    def review(
        self,
        scope: str,
        project: str,
        subject: str,
        event_id: str,
        approve: bool,
        expected: str | None,
    ) -> None:
        with self.data.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            events = self._events(db, scope, project)
            event = next((row for row in events if row["id"] == event_id), None)
            if not event:
                raise ProjectError("project_not_found", 404)
            if event["status"] != "pending":
                raise ProjectError("project_revision_conflict")
            if approve:
                current = next(
                    (
                        e
                        for e in reversed(events)
                        if e["status"] == "approved"
                        and e["topic"].casefold() == event["topic"].casefold()
                    ),
                    None,
                )
                if (current["id"] if current else None) != expected or (
                    current and current["sequence"] > event["sequence"]
                ):
                    raise ProjectError("project_revision_conflict")
            event.update(
                status="approved" if approve else "rejected",
                reviewed_by=subject,
                reviewed_at=datetime.now(UTC).isoformat(),
            )
            db.execute(
                "UPDATE project_changes SET payload=? WHERE id=?",
                (self.data.encode(event), event_id),
            )
            self._append_activity(db, scope, project, event)

    def counts(self, scope: str) -> dict[str, int]:
        with self.data.connect() as db:
            return dict(
                db.execute(
                    "SELECT state,count(*) FROM project_mail WHERE scope=? GROUP BY state",
                    (scope,),
                ).fetchall()
            )

    def queue(self, scope: str, state: str) -> list[dict[str, Any]]:
        with self.data.connect() as db:
            return [
                dict(
                    id=str(row[0]),
                    uid=row[1],
                    validity=row[2],
                    project=row[4],
                    **self.data.decode(row[3]),
                )
                for row in db.execute(
                    "SELECT seq,uid,validity,metadata,project FROM project_mail "
                    "WHERE scope=? AND state=? ORDER BY seq",
                    (scope, state),
                )
            ]

    def source(self, scope: str, source: int, project: str) -> tuple[bytes, str, int]:
        with self.data.connect() as db:
            row = db.execute(
                "SELECT original,validity,uid FROM project_mail WHERE scope=? AND seq=? AND project=?",
                (scope, source, project),
            ).fetchone()
        if not row or not row[0]:
            raise ProjectError("project_not_found", 404)
        return self.data.cipher.decrypt(row[0]), row[1], row[2]

    def can_claim(self, scope: str, source: int) -> bool:
        with self.data.connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM project_mail WHERE scope=? AND seq=? AND project='' "
                    "AND state='unassigned' AND original IS NOT NULL",
                    (scope, source),
                ).fetchone()
                is not None
            )
