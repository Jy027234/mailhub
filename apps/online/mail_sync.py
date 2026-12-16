"""Scoped, read-only IMAP header sync for the online workspace."""

from __future__ import annotations

import asyncio
import hashlib
import imaplib
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import UUID, uuid4

from asyncpg import PostgresError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import HTTPException
from mailhub.connectors.endpoints import imap_endpoint
from mailhub.connectors.imap_inventory import (
    HeaderDelta,
    ImapInventoryError,
    ImapMailboxReader,
)
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from zhiziagent_core_sdk import PlatformPrincipal

Recheck = Callable[[], Awaitable[None]]
Scope = dict[str, Any]
_Result = TypeVar("_Result")
_OWNER = "tenant_id = :tenant AND subject_id = :subject AND connection_id = :id"
_MANAGED = "provider = 'imap_smtp' AND credential_ref = 'online-imap://' || connection_id::text"
_DB_ERROR = "mailhub_database_not_ready"
_READY = text("""
    SELECT current_user = 'mailhub_sync' AND NOT rolsuper AND NOT rolbypassrls
       AND row_security_active('mail_connections'::regclass)
       AND row_security_active('mail_messages'::regclass)
       AND row_security_active('mail_threads'::regclass)
       AND row_security_active('mail_online_sync'::regclass)
       AND has_column_privilege('mail_connections', 'status', 'UPDATE')
       AND has_column_privilege('mail_connections', 'email_address', 'INSERT')
       AND has_column_privilege('mail_messages', 'provider_message_ref', 'INSERT')
       AND has_column_privilege('mail_messages', 'subject', 'SELECT')
       AND has_column_privilege('mail_messages', 'sender_address', 'SELECT')
       AND has_column_privilege('mail_messages', 'received_at', 'SELECT')
       AND has_column_privilege('mail_threads', 'provider_thread_ref', 'INSERT')
       AND has_table_privilege('mail_online_sync', 'INSERT')
       AND has_column_privilege('mail_online_sync', 'sealed_password', 'UPDATE')
       AND has_table_privilege('mail_online_sync', 'DELETE')
       AND NOT has_table_privilege('mail_connections', 'DELETE,TRUNCATE')
       AND NOT EXISTS (
            SELECT 1 FROM pg_class t
            WHERE oid IN ('mail_online_sync'::regclass, 'mail_messages'::regclass,
                          'mail_connections'::regclass, 'mail_threads'::regclass)
              AND (t.relowner = r.oid OR NOT t.relforcerowsecurity OR NOT EXISTS (
                  SELECT 1 FROM pg_policy WHERE polrelid = t.oid AND polname = 'online_owner'
              ))
       )
    FROM pg_roles r WHERE rolname = current_user
""")


def _identity(user: PlatformPrincipal) -> Scope:
    return {"tenant": user.tenant_id, "subject": user.user_id}


def _aad(scope: Scope) -> bytes:
    return json.dumps(
        [scope["tenant"], scope["subject"], str(scope["id"]), scope["email"]]
    ).encode()


def _state(row: Any) -> dict[str, Any]:
    return {
        "last_sync_at": row.last_sync_at.isoformat(),
        "visible": row.visible,
        "total": row.total,
        "remaining": row.remaining,
        "error": row.error,
    }


def _clean(value: str | None, length: int) -> str:
    return (value or "")[:length].replace("\0", "").encode("utf-8", "replace").decode()


async def _save_headers(
    conn: AsyncConnection, scope: Scope, delta: HeaderDelta, registered: set[int]
) -> None:
    rows = []
    for header in {h.uid: h for h in delta.headers}.values():
        if header.uid in registered:
            continue
        subject = _clean(header.subject, 2048)
        sender = _clean(header.from_address, 320)
        internet_id = _clean(header.message_id, 512) or None
        ref = f"INBOX:{delta.validity}:{header.uid}"
        facts = json.dumps([ref, internet_id, subject, sender, str(header.date)])
        rows.append(
            {
                "tenant": scope["tenant"],
                "id": scope["id"],
                "thread": uuid4(),
                "msg": uuid4(),
                "ref": ref,
                "internet": internet_id,
                "sender": sender,
                "participants": [sender] if sender else [],
                "title": subject,
                "received": header.date or datetime.now(UTC),
                "digest": hashlib.sha256(facts.encode()).hexdigest(),
            }
        )
    if not rows:
        return
    # Each UID gets one projection. No MIME fetch, guessed conversations or agent jobs.
    await conn.execute(
        text("""
        INSERT INTO mail_threads (thread_id, tenant_id, connection_id, provider_thread_ref,
            normalized_subject, participant_addresses, latest_at, message_count, revision)
        VALUES (:thread, :tenant, :id, :ref, :title, :participants, :received, 1, 1)
    """),
        rows,
    )
    await conn.execute(
        text("""
        INSERT INTO mail_messages (message_id, tenant_id, connection_id, thread_id,
            provider_message_ref, internet_message_id, sender_address, recipient_addresses,
            subject, received_at, content_sha256, revision, provider_metadata,
            analysis_status, observed_pending)
        VALUES (:msg, :tenant, :id, :thread, :ref, :internet, :sender, '{}',
            :title, :received, :digest, 1, '{"projection":"imap_headers_only"}',
            'review', false)
    """),
        rows,
    )


class MailSync:
    def __init__(
        self,
        repo: SqlAlchemyMailRepository,
        key: bytes,
        *,
        reader_factory: Callable[..., ImapMailboxReader] = ImapMailboxReader,
        netease_domains: frozenset[str] = frozenset(),
    ) -> None:
        if len(key) != 32:
            raise ValueError("mailhub_sync_key_invalid")
        material = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=b"mailhub/online/imap-password/v1",
        ).derive(key)
        self._cipher = AESGCM(material)
        self.repo = repo
        self._reader_factory = reader_factory
        self._netease_domains = netease_domains
        self._running: set[tuple[str, str, str]] = set()

    @asynccontextmanager
    async def _transaction(
        self, user: PlatformPrincipal | None = None
    ) -> AsyncIterator[AsyncConnection]:
        try:
            # The repository sets both RLS variables transaction-locally, even for reads.
            context = (
                self.repo._begin(tenant_id=user.tenant_id, subject_id=user.user_id)
                if user
                else self.repo.engine.begin()
            )
            async with context as conn:
                if not await conn.scalar(_READY):
                    raise HTTPException(503, _DB_ERROR)
                yield conn
        except IntegrityError:
            raise HTTPException(409, "connection_changed") from None
        except (SQLAlchemyError, PostgresError, OSError, TimeoutError):
            raise HTTPException(503, _DB_ERROR) from None

    async def check_ready(self) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                text("SELECT subject, sender_address, received_at FROM mail_messages LIMIT 0")
            )
            await conn.execute(
                text(
                    "SELECT sealed_password, uid_validity, last_sync_at, visible, total, "
                    "remaining, error FROM mail_online_sync LIMIT 0"
                )
            )

    async def states(self, user: PlatformPrincipal) -> dict[str, dict[str, Any]]:
        async with self._transaction(user) as conn:
            rows = await conn.execute(
                text("""
                SELECT connection_id, last_sync_at, visible, total, remaining, error
                FROM mail_online_sync WHERE tenant_id = :tenant AND subject_id = :subject
            """),
                _identity(user),
            )
            return {str(row.connection_id): _state(row) for row in rows}

    async def disconnect(self, user: PlatformPrincipal, connection_id: UUID) -> None:
        scope = {**_identity(user), "id": connection_id}
        async with self._transaction(user) as conn:
            found = await conn.scalar(
                text(f"""
                UPDATE mail_connections SET status = 'revoked', updated_at = now(),
                    revision = revision + 1, credential_version = credential_version + 1
                WHERE {_OWNER} AND {_MANAGED} AND status IN ('active', 'reauthorization_required')
                RETURNING connection_id
            """),
                scope,
            )
            if not found:
                raise HTTPException(404, "connection_not_found")
            await conn.execute(text(f"DELETE FROM mail_online_sync WHERE {_OWNER}"), scope)

    async def bind(
        self, user: PlatformPrincipal, email: str, password: str, recheck: Recheck
    ) -> dict[str, Any]:
        email = email.strip().lower()
        if not re.fullmatch(r"[!-~]{1,512}", password):
            raise HTTPException(422, "invalid_request")
        self._endpoint(email)
        return await self._run(user, recheck, email=email, password=password)

    async def sync(
        self, user: PlatformPrincipal, connection_id: UUID, recheck: Recheck
    ) -> dict[str, Any]:
        return await self._run(user, recheck, connection_id=connection_id)

    def _endpoint(self, email: str) -> tuple[str, int]:
        if len(email) > 254 or not re.fullmatch(r"[a-z0-9_.+\-]{1,64}@[a-z0-9.-]+", email):
            raise HTTPException(422, "invalid_request")
        domain = email.partition("@")[2]
        host = "imap.qiye.163.com" if domain in self._netease_domains else ""
        try:
            return imap_endpoint(email, host, 993)
        except ValueError:
            raise HTTPException(422, "imap_unsupported") from None

    def _open(self, scope: Scope, sealed: bytes) -> str:
        try:
            return self._cipher.decrypt(sealed[:12], sealed[12:], _aad(scope)).decode()
        except (InvalidTag, ValueError):
            raise HTTPException(503, "mailhub_sync_key_invalid") from None

    async def _read(
        self, scope: Scope, password: str, validity: str | None, registered: set[int]
    ) -> HeaderDelta:
        def read(reader: ImapMailboxReader) -> HeaderDelta:
            return reader.read_new_headers(
                {"username": scope["email"], "password": password},
                "INBOX",
                validity=validity,
                registered=registered,
            )

        return await self._with_reader(scope, read)

    async def _with_reader(
        self, scope: Scope, operation: Callable[[ImapMailboxReader], _Result]
    ) -> _Result:
        host, port = self._endpoint(scope["email"])
        key = (scope["tenant"], scope["subject"], scope["email"])
        if key in self._running or len(self._running) >= 4:
            raise HTTPException(409, "sync_busy")

        def read() -> _Result:
            return operation(self._reader_factory(host, imap_port=port, timeout_seconds=12))

        def release(task: asyncio.Task[_Result]) -> None:
            self._running.discard(key)
            if not task.cancelled():
                # Consume any exception even if cancellation detached the HTTP request.
                task.exception()

        self._running.add(key)
        try:
            task = asyncio.create_task(asyncio.to_thread(read))
            # Cancellation must not release a slot while a blocking IMAP call is still live.
            task.add_done_callback(release)
            return await asyncio.shield(task)
        except ImapInventoryError as exc:
            cause = exc.__cause__
            if exc.code == "imap_auth_failed" or (
                exc.code == "imap_provider_unavailable"
                and isinstance(cause, imaplib.IMAP4.error)
                and not isinstance(cause, imaplib.IMAP4.abort)
            ):
                raise HTTPException(422, "imap_auth_failed") from None
            raise HTTPException(502, "imap_unavailable") from None
        except (OSError, ValueError, OverflowError, imaplib.IMAP4.error):
            raise HTTPException(502, "imap_unavailable") from None

    async def _fetch(
        self,
        user: PlatformPrincipal,
        scope: Scope,
        password: str,
        validity: str | None,
        registered: set[int],
        recheck: Recheck,
    ) -> HeaderDelta:
        try:
            return await self._read(scope, password, validity, registered)
        except HTTPException as exc:
            if exc.detail != "imap_unavailable":
                raise
        # Retry once. Do not reuse authorization after a disconnect or a session change.
        await asyncio.sleep(0.5)
        await recheck()
        if scope["revision"] is not None:
            async with self._transaction(user) as conn:
                revision = await conn.scalar(
                    text(f"SELECT revision FROM mail_connections WHERE {_OWNER} AND {_MANAGED}"),
                    scope,
                )
                if revision != scope["revision"]:
                    raise HTTPException(409, "connection_changed")
        return await self._read(scope, password, validity, registered)

    async def _run(
        self,
        user: PlatformPrincipal,
        recheck: Recheck,
        *,
        email: str | None = None,
        password: str | None = None,
        connection_id: UUID | None = None,
    ) -> dict[str, Any]:
        binding = password is not None
        scope = {**_identity(user), "id": connection_id, "email": email}
        lookup = "email_address = :email" if binding else "connection_id = :id"
        registered: set[int] = set()
        async with self._transaction(user) as conn:
            row = (
                await conn.execute(
                    text(f"""
                SELECT connection_id, email_address, status, revision, sealed_password, uid_validity
                FROM mail_connections LEFT JOIN mail_online_sync
                USING (connection_id, tenant_id, subject_id)
                WHERE tenant_id = :tenant AND subject_id = :subject AND {_MANAGED} AND {lookup}
            """),
                    scope,
                )
            ).first()
            if not binding:
                if not row or row.status == "revoked":
                    raise HTTPException(404, "connection_not_found")
                if row.status == "reauthorization_required":
                    raise HTTPException(422, "imap_auth_failed")
            if row and row.status not in ("active", "revoked", "reauthorization_required"):
                raise HTTPException(409, "connection_changed")
            scope.update(
                id=row.connection_id if row else uuid4(),
                email=row.email_address if row else email,
                revision=row.revision if row else None,
            )
            validity = row.uid_validity if row else None
            if validity:
                refs = await conn.scalars(
                    text(f"""
                    SELECT provider_message_ref FROM mail_messages
                    JOIN mail_connections USING (connection_id, tenant_id)
                    WHERE {_OWNER} AND {_MANAGED}
                """),
                    scope,
                )
                prefix = f"INBOX:{validity}:"
                registered = {int(ref[len(prefix) :]) for ref in refs if ref.startswith(prefix)}

        if password is None:
            if not row or not row.sealed_password:
                raise HTTPException(409, "connection_changed")
            password = self._open(scope, row.sealed_password)
        try:
            delta = await self._fetch(user, scope, password, validity, registered, recheck)
        except HTTPException as exc:
            if not binding and exc.detail in ("imap_auth_failed", "imap_unavailable"):
                await recheck()
                scope["status"] = (
                    "reauthorization_required" if exc.detail == "imap_auth_failed" else "active"
                )
                async with self._transaction(user) as conn:
                    await self._advance(conn, scope, False)
                    await conn.execute(
                        text(f"UPDATE mail_online_sync SET error = :error WHERE {_OWNER}"),
                        {**scope, "error": exc.detail},
                    )
            raise

        await recheck()
        nonce = os.urandom(12)
        scope.update(
            status="active",
            validity=delta.validity,
            visible=delta.visible,
            total=delta.total,
            remaining=delta.remaining + delta.missing,
            sealed=nonce + self._cipher.encrypt(nonce, password.encode(), _aad(scope)),
        )
        async with self._transaction(user) as conn:
            await self._advance(conn, scope, binding)
            if row and validity != delta.validity:
                # Retire the old generation atomically, including on rebind after revocation.
                for table in ("mail_messages", "mail_threads"):
                    await conn.execute(
                        text(f"""
                        DELETE FROM {table} WHERE tenant_id = :tenant AND connection_id = :id
                        AND EXISTS (SELECT 1 FROM mail_connections WHERE {_OWNER} AND {_MANAGED})
                    """),
                        scope,
                    )
                registered.clear()
            await _save_headers(conn, scope, delta, registered)
            state = (
                await conn.execute(
                    text("""
                INSERT INTO mail_online_sync (connection_id, tenant_id, subject_id,
                    sealed_password, uid_validity, last_sync_at, visible, total, remaining)
                VALUES (:id, :tenant, :subject, :sealed, :validity, now(),
                    :visible, :total, :remaining)
                ON CONFLICT (connection_id) DO UPDATE SET
                    sealed_password = EXCLUDED.sealed_password,
                    uid_validity = EXCLUDED.uid_validity, last_sync_at = EXCLUDED.last_sync_at,
                    visible = EXCLUDED.visible, total = EXCLUDED.total,
                    remaining = EXCLUDED.remaining, error = NULL
                WHERE mail_online_sync.tenant_id = :tenant
                  AND mail_online_sync.subject_id = :subject
                RETURNING last_sync_at, visible, total, remaining, error
            """),
                    scope,
                )
            ).one()
            return {"connection_id": str(scope["id"]), **_state(state)}

    @staticmethod
    async def _advance(conn: AsyncConnection, scope: Scope, binding: bool) -> None:
        # Fence the entire transaction on the revision seen before network I/O.
        # Disconnect and competing bind/sync commits both invalidate an old read.
        if scope["revision"] is None:
            await conn.execute(
                text("""
                INSERT INTO mail_connections (connection_id, tenant_id, subject_id, email_address,
                    provider, credential_ref, status, revision, content_mode,
                    created_at, updated_at)
                VALUES (:id, :tenant, :subject, :email, 'imap_smtp', :ref, 'active',
                    1, 'metadata_only', now(), now())
            """),
                {**scope, "ref": f"online-imap://{scope['id']}"},
            )
            return
        found = await conn.scalar(
            text(f"""
            UPDATE mail_connections SET status = :status, revision = revision + 1,
                credential_version = credential_version + :bump, updated_at = now()
            WHERE {_OWNER} AND {_MANAGED} AND revision = :revision AND email_address = :email
            RETURNING connection_id
        """),
            {**scope, "bump": int(binding)},
        )
        if not found:
            raise HTTPException(409, "connection_changed")
