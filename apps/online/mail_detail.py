"""Read a single owned INBOX message on demand, without caching its contents."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import UUID

import mailhub
from fastapi import HTTPException
from mailhub.connectors.imap_inventory import ImapInventoryError, ImapMailboxReader
from mailhub.mime import MAX_MESSAGE_BYTES, MAX_SOURCE_CHARS, _walk_parts, extract_parsed_message
from sqlalchemy import text

if TYPE_CHECKING:
    from mail_sync import MailSync, Recheck
    from zhiziagent_core_sdk import PlatformPrincipal

_Result = TypeVar("_Result")
_REF = re.compile(r"INBOX:([1-9][0-9]{0,9}):([1-9][0-9]{0,9})")
_MAX_PARTS = 256
MAX_OCR_BYTES = 8 * 1024 * 1024


def _plain(value: str) -> str:
    return value.replace("\0", "").encode("utf-8", "replace").decode()


def _parse_mime(raw: bytes) -> EmailMessage:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if sum(1 for _ in message.walk()) > _MAX_PARTS:
        raise ValueError("message_part_limit")
    return message


def _attachment(raw: bytes, index: int) -> dict[str, Any]:
    # Use the same indices as the detail view. Do not run any document parsers
    # or include names, headers, the body, or any other attachment in the result.
    for position, part in enumerate(_walk_parts(_parse_mime(raw)), 1):
        if position == index:
            data = part.get_payload(decode=True) or b""
            if len(data) > MAX_OCR_BYTES:
                return {"error": "attachment_too_large"}
            return {"mime": part.get_content_type(), "data": base64.b64encode(data).decode()}
    return {"error": "attachment_not_found"}


def _parse_message(raw: bytes) -> dict[str, Any]:
    message = _parse_mime(raw)
    parsed = extract_parsed_message(message, preserve_plain=True)
    issues = parsed["issues"]
    if "message_body_unreadable" in issues or "message_attachment_scan_incomplete" in issues:
        raise ValueError("message_unreadable")
    remaining = MAX_SOURCE_CHARS
    attachments = []
    # The shared extractor omits byte counts. Use its exact traversal order, including
    # zero-length parts and inline images, so sizes never shift to another attachment.
    pairs = zip(_walk_parts(message), parsed["attachments"], strict=True)
    for index, (part, item) in enumerate(pairs, 1):
        data = part.get_payload(decode=True)
        size = (
            len(data)
            if data is not None
            else sum(len(child.as_bytes(policy=policy.SMTP)) for child in part.iter_parts())
        )
        value = _plain(item["text"])
        status = item["status"]
        if len(value) > remaining or (
            len(value) == MAX_SOURCE_CHARS and "text_truncated_size_limit" in issues
        ):
            status = "truncated"
        attachments.append(
            {
                "index": index,
                "filename": _plain(item["name"]),
                "mime": _plain(item["mime"][:128]),
                "size": size,
                "status": status,
                "text": value[:remaining],
            }
        )
        remaining -= min(remaining, len(value))
    return {
        "body_text": _plain(parsed["body_text"]),
        "attachments": attachments,
        "issues": issues,
    }


def _extract(raw: bytes, index: int | None = None) -> dict[str, Any]:
    # Keep document parsers out of the server process. No credentials, command-line
    # message data, temporary files, external uploads or parser diagnostics in logs.
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
    env["PYTHONPATH"] = str(Path(mailhub.__file__).resolve().parents[1])
    command = [sys.executable, "-B", __file__]
    if index is not None:
        command.append(str(index))
    try:
        result = subprocess.run(
            command,
            env=env,
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (OSError, subprocess.SubprocessError, ValueError):
        raise HTTPException(422, "message_unreadable") from None


class MailDetail:
    def __init__(self, sync: MailSync) -> None:
        self.sync = sync

    async def _lookup(self, user: PlatformPrincipal, message_id: UUID) -> Any:
        from mail_sync import _MANAGED, _identity

        async with self.sync._transaction(user) as conn:
            rows = await conn.execute(
                text(f"""
                SELECT connection_id, email_address, c.revision, sealed_password, uid_validity,
                       provider_message_ref, m.subject, sender_address, received_at
                FROM mail_connections c
                JOIN mail_online_sync USING (tenant_id, subject_id, connection_id)
                JOIN mail_messages m USING (tenant_id, connection_id)
                WHERE tenant_id = :tenant AND subject_id = :subject AND {_MANAGED}
                  AND c.status = 'active' AND m.message_id = :message
            """),
                {**_identity(user), "message": message_id},
            )
            return rows.one_or_none()

    @staticmethod
    def _uid(row: Any) -> int:
        if row is None:
            raise HTTPException(404, "message_not_found")
        ref = _REF.fullmatch(row.provider_message_ref)
        if not ref or ref[1] != row.uid_validity or max(int(ref[1]), int(ref[2])) > 0xFFFFFFFF:
            raise HTTPException(409, "connection_changed")
        return int(ref[2])

    async def ensure_visible(self, user: PlatformPrincipal, message_id: UUID) -> None:
        self._uid(await self._lookup(user, message_id))

    async def _fetch(
        self,
        user: PlatformPrincipal,
        message_id: UUID,
        recheck: Recheck,
        consume: Callable[[bytes, Any], _Result],
    ) -> _Result:
        await recheck()
        row = await self._lookup(user, message_id)
        uid = self._uid(row)
        scope = {
            "tenant": user.tenant_id,
            "subject": user.user_id,
            "id": row.connection_id,
            "email": row.email_address,
        }
        password = self.sync._open(scope, row.sealed_password)

        def read(reader: ImapMailboxReader) -> _Result:
            try:
                raw = reader.fetch_by_uid(
                    {"username": row.email_address, "password": password},
                    "INBOX",
                    row.uid_validity,
                    uid,
                    max_bytes=MAX_MESSAGE_BYTES,
                )
            except ImapInventoryError as exc:
                if exc.code == "imap_uidvalidity_changed":
                    raise HTTPException(409, "connection_changed") from None
                if exc.code == "imap_message_not_returned":
                    raise HTTPException(404, "message_not_found") from None
                if exc.code == "imap_message_too_large":
                    raise HTTPException(413, "message_too_large") from None
                raise
            if not raw:
                raise HTTPException(422, "message_unreadable")
            if len(raw) > MAX_MESSAGE_BYTES:
                raise HTTPException(413, "message_too_large")
            return consume(raw, row)

        try:
            async with asyncio.timeout(35):
                result = await self.sync._with_reader(scope, read)
        except TimeoutError:
            raise HTTPException(502, "imap_unavailable") from None
        # No DB transaction spans network I/O. Recheck both the viewer and the
        # whole projection, including revisions, after the blocking work finishes.
        await recheck()
        if await self._lookup(user, message_id) != row:
            raise HTTPException(409, "connection_changed")
        return result

    async def read(
        self, user: PlatformPrincipal, message_id: UUID, recheck: Recheck
    ) -> dict[str, Any]:
        def detail(raw: bytes, row: Any) -> dict[str, Any]:
            return {
                "message_id": str(message_id),
                "subject": row.subject,
                "sender_address": row.sender_address,
                "received_at": row.received_at.isoformat(),
                **_extract(raw),
            }

        return await self._fetch(user, message_id, recheck, detail)

    async def raw(self, user: PlatformPrincipal, message_id: UUID, recheck: Recheck) -> bytes:
        return await self._fetch(user, message_id, recheck, lambda raw, _: raw)


if __name__ == "__main__":
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    raw = sys.stdin.buffer.read()
    result = _parse_message(raw) if len(sys.argv) == 1 else _attachment(raw, int(sys.argv[1]))
    sys.stdout.buffer.write(json.dumps(result).encode())
