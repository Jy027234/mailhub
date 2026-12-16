"""Explicit, one-use SMTP confirmations. There is no retry or background sender."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import smtplib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from mail_detail import MailDetail
from mail_sync import _DB_ERROR, _MANAGED, MailSync, Recheck, _identity
from mailhub.connectors.endpoints import smtp_endpoint
from mailhub.connectors.imap_smtp import ImapSmtpConnector
from mailhub.errors import OutcomeUnknownError, ProviderFailureError, ValidationError
from mailhub.mime import MAX_SOURCE_CHARS
from mailhub.ports import ProviderSendRequest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection
from zhiziagent_core_sdk import PlatformPrincipal

_TTL = 300
_OWNER = "tenant_id = :tenant AND subject_id = :subject"
_COLUMNS = "preview_id, connection_id, action, status, created_at"
_READY = text("""
    SELECT row_security_active(t.oid) AND t.relforcerowsecurity AND t.relowner <> r.oid
       AND EXISTS (SELECT 1 FROM pg_policy WHERE polrelid=t.oid AND polname='online_owner')
       AND has_table_privilege(t.oid, 'SELECT')
       AND has_column_privilege(t.oid, 'preview_id', 'INSERT')
       AND has_column_privilege(t.oid, 'status', 'UPDATE')
       AND has_column_privilege('mail_messages', 'internet_message_id', 'SELECT')
       AND NOT has_column_privilege(t.oid, 'preview_id', 'UPDATE')
       AND NOT has_table_privilege(t.oid, 'DELETE,TRUNCATE')
      FROM pg_class t JOIN pg_roles r ON r.rolname=current_user
     WHERE t.oid='mail_online_outbox'::regclass
""")
_ADDRESS = re.compile(
    r"[a-zA-Z0-9_+\-]+(?:\.[a-zA-Z0-9_+\-]+)*@"
    r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}"
)
_MESSAGE_ID = re.compile(r"<[a-zA-Z0-9._+\-=]{1,245}@[a-zA-Z0-9.-]{1,253}>")


def _address(value: str) -> str:
    if len(value) > 254 or len(value.partition("@")[0]) > 64 or not _ADDRESS.fullmatch(value):
        raise HTTPException(422, "invalid_request")
    return value


def _receipt(row: Any) -> dict[str, str]:
    return {
        "preview_id": str(row.preview_id),
        "connection_id": str(row.connection_id),
        "action": row.action,
        "status": row.status,
        "created_at": row.created_at.isoformat(),
    }


@dataclass(frozen=True, slots=True, repr=False)
class _Preview:
    owner: tuple[str, str, str]
    deadline: float
    version: int
    sender: str
    action: str
    message_id: UUID | None
    request: ProviderSendRequest


class Outbox:
    def __init__(self, sync: MailSync) -> None:
        self.sync = sync
        self.detail = MailDetail(sync)
        self._pending: dict[UUID, _Preview] = {}
        self._running: dict[UUID, asyncio.Task[dict[str, str]]] = {}

    @asynccontextmanager
    async def _transaction(
        self, user: PlatformPrincipal | None = None
    ) -> AsyncIterator[AsyncConnection]:
        async with self.sync._transaction(user) as conn:
            if not await conn.scalar(_READY):
                raise HTTPException(503, _DB_ERROR)
            yield conn

    async def check_ready(self) -> None:
        async with self._transaction() as conn:
            await conn.execute(text(f"SELECT {_COLUMNS} FROM mail_online_outbox LIMIT 0"))

    async def history(self, user: PlatformPrincipal) -> list[dict[str, str]]:
        async with self._transaction(user) as conn:
            rows = await conn.execute(
                text(f"""
                SELECT {_COLUMNS} FROM mail_online_outbox WHERE {_OWNER}
                ORDER BY created_at DESC, preview_id LIMIT 30
                """),
                _identity(user),
            )
            return [_receipt(row) for row in rows]

    def _connector(self, sender: str) -> ImapSmtpConnector:
        imap, _ = self.sync._endpoint(_address(sender))
        host = "smtp.qiye.163.com" if imap == "imap.qiye.163.com" else ""
        try:
            smtp, port = smtp_endpoint(sender, host)
        except ValueError:
            raise HTTPException(422, "smtp_unsupported") from None
        return ImapSmtpConnector(
            imap_host=imap,
            smtp_host=smtp,
            smtp_port=port,
            timeout_seconds=12,
            send_enabled=True,
            retry_attempts=1,
        )

    @staticmethod
    async def _binding(
        conn: AsyncConnection, user: PlatformPrincipal, connection_id: UUID, message_id: UUID | None
    ) -> Any:
        # Serialize the final claim with disconnect/rebind, never hold locks across SMTP.
        rows = await conn.execute(
            text(f"""
            SELECT c.email_address, c.credential_version, sealed_password, uid_validity,
                   m.provider_message_ref, m.sender_address, m.internet_message_id
              FROM mail_connections c
              JOIN mail_online_sync USING (tenant_id,subject_id,connection_id)
              LEFT JOIN (SELECT tenant_id, connection_id, provider_message_ref, sender_address,
                                internet_message_id FROM mail_messages WHERE message_id=:message) m
                   USING (tenant_id, connection_id)
             WHERE c.tenant_id=:tenant AND c.subject_id=:subject AND c.connection_id=:id
               AND {_MANAGED} AND c.status='active'
             FOR SHARE OF c
            """),
            {**_identity(user), "id": connection_id, "message": message_id},
        )
        row = rows.one_or_none()
        if not row:
            raise HTTPException(404, "connection_not_found")
        if message_id:
            if not row.provider_message_ref:
                raise HTTPException(404, "message_not_found")
            MailDetail._uid(row)
        return row

    async def prepare(
        self,
        user: PlatformPrincipal,
        *,
        session_id: str,
        connection_id: UUID,
        action: str,
        message_id: UUID | None,
        recipient: str,
        subject: str,
        body: str,
        recheck: Recheck,
    ) -> dict[str, Any]:
        if (
            not session_id
            or action not in ("compose", "reply", "forward")
            or (action == "compose") != (message_id is None)
            or not subject.strip()
            or len(subject) > 200
            or not subject.isprintable()
            or re.search(r"=\?.*?\?=", subject)
            or not body.strip()
            or len(body) > 20_000
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", body)
        ):
            raise HTTPException(422, "invalid_request")
        body = body.replace("\r\n", "\n").replace("\r", "\n")
        await recheck()
        async with self._transaction(user) as conn:
            row = await self._binding(conn, user, connection_id, message_id)
        self._connector(row.email_address)
        reply_ref = None
        if action == "reply":
            if recipient and recipient != row.sender_address:
                raise HTTPException(422, "invalid_request")
            recipient = row.sender_address or ""
            if _MESSAGE_ID.fullmatch(row.internet_message_id or ""):
                reply_ref = row.internet_message_id
        _address(recipient)
        if action == "forward" and message_id:
            source = await self.detail.read(user, message_id, recheck)
            quoted = source["body_text"]
            if (
                not quoted.strip()
                or len(quoted) >= MAX_SOURCE_CHARS
                or "text_truncated_size_limit" in source["issues"]
            ):
                raise HTTPException(422, "forward_incomplete")
            local_time = datetime.fromisoformat(source["received_at"]).astimezone(
                timezone(timedelta(hours=8))
            )
            body += (
                "\n\n---------- 转发的邮件 ----------\n"
                f"发件人：{source['sender_address']}\n时间：{local_time:%Y-%m-%d %H:%M} (UTC+8)\n"
                f"主题：{source['subject']}\n\n{quoted}"
            )

        owner = (user.tenant_id, user.user_id, session_id)
        if len(self._pending) >= 128 or sum(p.owner == owner for p in self._pending.values()) >= 8:
            raise HTTPException(429, "send_busy")
        key = uuid4()
        request = ProviderSendRequest(
            operation_id=key,
            connection_id=connection_id,
            thread_ref=None,
            recipient_addresses=(recipient,),
            subject=subject,
            body_text=body,
            content_sha256=hashlib.sha256(
                json.dumps([recipient, subject, body]).encode()
            ).hexdigest(),
            idempotency_key=str(key),
            in_reply_to_message_ref=reply_ref,
        )
        self._pending[key] = _Preview(
            owner,
            monotonic() + _TTL,
            row.credential_version,
            row.email_address,
            action,
            message_id,
            request,
        )
        asyncio.get_running_loop().call_later(_TTL, self._pending.pop, key, None)
        return {
            "preview_id": str(key),
            "expires_at": (datetime.now(UTC) + timedelta(seconds=_TTL)).isoformat(),
            "connection_id": str(connection_id),
            "message_id": str(message_id) if message_id else None,
            "action": action,
            "sender": row.email_address,
            "recipient": recipient,
            "subject": subject,
            "body": body,
        }

    async def send(
        self, user: PlatformPrincipal, *, session_id: str, preview_id: UUID, recheck: Recheck
    ) -> dict[str, str]:
        await recheck()
        preview = self._pending.get(preview_id)
        if (
            not preview
            or preview.owner != (user.tenant_id, user.user_id, session_id)
            or monotonic() >= preview.deadline
        ):
            raise HTTPException(409, "preview_unavailable")
        cid = preview.request.connection_id
        if cid in self._running or len(self._running) >= 4:
            raise HTTPException(409, "send_busy")
        # Consume synchronously before the next await. Never put a claimed draft back.
        del self._pending[preview_id]
        task = asyncio.create_task(self._submit(user, preview, recheck))
        self._running[cid] = task

        def release(done: asyncio.Task[dict[str, str]]) -> None:
            del self._running[cid]
            if not done.cancelled():
                done.exception()

        task.add_done_callback(release)
        return await asyncio.shield(task)

    async def _submit(
        self, user: PlatformPrincipal, preview: _Preview, recheck: Recheck
    ) -> dict[str, str]:
        request = preview.request
        scope = {
            **_identity(user),
            "id": request.connection_id,
            "email": preview.sender,
            "key": request.operation_id,
            "action": preview.action,
        }
        connector = self._connector(preview.sender)
        await recheck()
        async with self._transaction(user) as conn:
            row = await self._binding(conn, user, request.connection_id, preview.message_id)
            if row.credential_version != preview.version or row.email_address != preview.sender:
                raise HTTPException(409, "connection_changed")
            if preview.action == "reply" and row.sender_address != request.recipient_addresses[0]:
                raise HTTPException(409, "connection_changed")
            password = self.sync._open(scope, row.sealed_password)
            if monotonic() >= preview.deadline:
                raise HTTPException(409, "preview_unavailable")
            # The primary key and unknown outcome are committed BEFORE any network I/O.
            claim = await conn.execute(
                text(f"""
                INSERT INTO mail_online_outbox
                  (preview_id, tenant_id, subject_id, connection_id, action)
                VALUES (:key, :tenant, :subject, :id, :action)
                ON CONFLICT (preview_id) DO NOTHING RETURNING {_COLUMNS}
                """),
                scope,
            )
            record = claim.one_or_none()
            if not record:
                raise HTTPException(409, "preview_unavailable")
            receipt = _receipt(record)
        try:
            await connector.send(
                request, credential={"username": preview.sender, "password": password}
            )
            status = "accepted"
        except OutcomeUnknownError as exc:
            if not isinstance(
                exc.__cause__,
                (
                    smtplib.SMTPAuthenticationError,
                    smtplib.SMTPSenderRefused,
                    smtplib.SMTPRecipientsRefused,
                    smtplib.SMTPDataError,
                ),
            ):
                return receipt
            status = "failed"
        except (ProviderFailureError, ValidationError):
            status = "failed"
        except Exception:
            # Provider diagnostics can contain credentials, addresses or message data.
            return receipt
        try:
            async with self._transaction(user) as conn:
                saved = await conn.scalar(
                    text(f"""
                    UPDATE mail_online_outbox SET status=:status WHERE {_OWNER}
                      AND preview_id=:key AND status='unknown' RETURNING status
                    """),
                    {**scope, "status": status},
                )
                if not saved:
                    return receipt
        except HTTPException:
            return receipt
        return {**receipt, "status": status}
