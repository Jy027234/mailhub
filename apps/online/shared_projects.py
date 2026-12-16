"""Explicit, time-limited publication of project summaries within one tenant."""

from __future__ import annotations

import hmac
import json
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from offline import can_read
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from zhiziagent_core_sdk import PlatformPrincipal

Recheck = Callable[[], Awaitable[None]]
_AUTHOR_LIMIT = 20
_TENANT_LIMIT = 100
_ACTIVE = "tenant_id = :tenant_id AND expires_at > statement_timestamp()"
_MINE = _ACTIVE + " AND subject_id = :subject_id"


class _Snapshot(BaseModel):
    # Match the maximum aggregate of the assistant's 20 retained project updates.
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=4020)
    todos: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(max_length=160)


def _scope(user: PlatformPrincipal) -> dict[str, str]:
    if not user.tenant_id or not user.user_id or "mailhub" not in user.apps or not can_read(user):
        raise HTTPException(403, "mail_read_required")
    return {"tenant_id": user.tenant_id, "subject_id": user.user_id}


def _aad(tenant: str, author: str, share_id: UUID, project_key: bytes, expires: datetime) -> bytes:
    return json.dumps(
        [tenant, author, str(share_id), project_key.hex(), expires.astimezone(UTC).isoformat()]
    ).encode()


class SharedProjects:
    def __init__(self, repo: SqlAlchemyMailRepository, key: bytes):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        if len(key) != 32:
            raise ValueError("mailhub_share_key_invalid")
        material = HKDF(
            algorithm=hashes.SHA256(), length=64, salt=None, info=b"mailhub/online/shared/v1"
        ).derive(key)
        self._cipher = AESGCM(material[:32])
        self._lookup_key = material[32:]
        self._repo = repo

    async def check_ready(self) -> None:
        async with self._repo.engine.connect() as conn:
            safe = await conn.scalar(
                text("""
                SELECT current_user = 'mailhub_sync' AND NOT r.rolsuper AND NOT r.rolbypassrls
                   AND row_security_active(t.oid) AND t.relforcerowsecurity AND t.relowner <> r.oid
                   AND (SELECT count(*) FROM pg_policy WHERE polrelid=t.oid AND polname IN
                        ('shared_read','shared_publish','shared_update','shared_revoke')) = 4
                   AND has_table_privilege(t.oid, 'SELECT') AND has_table_privilege(t.oid, 'DELETE')
                   AND NOT has_table_privilege(t.oid, 'TRUNCATE')
                   AND has_column_privilege(t.oid, 'payload', 'INSERT')
                   AND has_column_privilege(t.oid, 'payload', 'UPDATE')
                   AND NOT has_column_privilege(t.oid, 'subject_id', 'UPDATE')
                  FROM pg_class t JOIN pg_roles r ON r.rolname=current_user
                 WHERE t.oid='mail_shared_projects'::regclass
            """)
            )
            if not safe:
                raise HTTPException(503, "mailhub_database_not_ready")

    async def list(self, user: PlatformPrincipal) -> list[dict[str, Any]]:
        from cryptography.exceptions import InvalidTag

        scope = _scope(user)
        async with self._repo._connect(**scope) as conn:
            rows = await conn.execute(
                text(f"""
                    SELECT share_id, subject_id, project_key, expires_at, payload
                      FROM mail_shared_projects WHERE {_ACTIVE}
                     ORDER BY expires_at DESC, share_id LIMIT :limit
                """),
                {**scope, "limit": _TENANT_LIMIT},
            )
        items = []
        for row in rows:
            aad = _aad(
                user.tenant_id, row.subject_id, row.share_id, row.project_key, row.expires_at
            )
            try:
                raw = self._cipher.decrypt(row.payload[:12], row.payload[12:], aad)
                snapshot = _Snapshot.model_validate_json(raw)
            except (ValueError, InvalidTag):
                raise HTTPException(503, "mailhub_share_unavailable") from None
            items.append(
                {
                    "id": str(row.share_id),
                    **snapshot.model_dump(),
                    "mine": row.subject_id == user.user_id,
                    "expires_at": row.expires_at.astimezone(UTC).isoformat(),
                }
            )
        return items

    async def publish(self, user: PlatformPrincipal, project: dict, recheck: Recheck) -> None:
        scope = _scope(user)
        try:
            pid = project["id"]
            if not isinstance(pid, str) or not re.fullmatch(r"[a-f0-9]{32}", pid):
                raise ValueError
            # The caller re-reads and confirms these exact fields. Do not copy
            # references, private project IDs, authors, chat or other personal state.
            snapshot = _Snapshot.model_validate({k: project[k] for k in _Snapshot.model_fields})
        except (KeyError, ValueError, TypeError):
            raise HTTPException(422, "mailhub_share_invalid") from None
        lookup = json.dumps([user.tenant_id, user.user_id, pid]).encode()
        project_key = hmac.digest(self._lookup_key, lookup, "sha256")
        params = {**scope, "project_key": project_key}
        async with self._repo._connect(**scope) as conn:
            existing = (
                await conn.execute(
                    text(
                        f"SELECT share_id, expires_at FROM mail_shared_projects WHERE {_MINE} "
                        "AND project_key = :project_key"
                    ),
                    params,
                )
            ).one_or_none()

        # Do not hold a connection while consulting Core. A revoke or another
        # update during the check must not be overwritten by the pending publish.
        await recheck()
        async with self._repo._begin(**scope) as conn:
            if not await conn.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": "mailhub/shared/" + user.tenant_id},
            ):
                raise HTTPException(409, "mailhub_share_changed")
            counts = (
                await conn.execute(
                    text(f"""
                    SELECT count(*) AS total,
                           count(*) FILTER (WHERE subject_id = :subject_id) AS owned,
                           count(*) FILTER (WHERE subject_id = :subject_id
                                      AND project_key = :project_key) AS matches,
                           statement_timestamp() + interval '168 hours' AS expires
                      FROM mail_shared_projects WHERE {_ACTIVE}
                """),
                    params,
                )
            ).one()
            if counts.matches != int(existing is not None):
                raise HTTPException(409, "mailhub_share_changed")
            if not existing and (counts.owned >= _AUTHOR_LIMIT or counts.total >= _TENANT_LIMIT):
                raise HTTPException(409, "mailhub_share_limit")
            share_id = existing.share_id if existing else uuid4()
            aad = _aad(user.tenant_id, user.user_id, share_id, project_key, counts.expires)
            nonce = os.urandom(12)
            payload = nonce + self._cipher.encrypt(nonce, snapshot.model_dump_json().encode(), aad)
            if existing:
                query = (
                    "UPDATE mail_shared_projects SET payload=:payload, expires_at=:expires, "
                    f"published_at=statement_timestamp() WHERE {_MINE} AND share_id=:share_id "
                    "AND project_key=:project_key AND expires_at=:previous"
                )
                params["previous"] = existing.expires_at
            else:
                query = (
                    "INSERT INTO mail_shared_projects "
                    "(share_id, tenant_id, subject_id, project_key, expires_at, payload) "
                    "VALUES (:share_id, :tenant_id, :subject_id, :project_key, :expires, :payload)"
                )
            result = await conn.scalar(
                text(query + " RETURNING share_id"),
                {**params, "share_id": share_id, "expires": counts.expires, "payload": payload},
            )
            if result is None:
                raise HTTPException(409, "mailhub_share_changed")

    async def revoke(self, user: PlatformPrincipal, id: UUID, recheck: Recheck) -> None:
        scope = _scope(user)
        await recheck()
        async with self._repo._begin(**scope) as conn:
            result = await conn.scalar(
                text(
                    f"DELETE FROM mail_shared_projects WHERE {_MINE} "
                    "AND share_id=:share_id RETURNING share_id"
                ),
                {**scope, "share_id": id},
            )
            if result is None:
                raise HTTPException(404, "mailhub_share_missing")
