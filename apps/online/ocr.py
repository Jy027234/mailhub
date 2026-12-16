"""Opt-in, single-attachment OCR against a configured internal ParseCore origin."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from mail_detail import MailDetail, _extract, _plain
from mailhub.mime import MAX_SOURCE_CHARS

if TYPE_CHECKING:
    from mail_sync import Recheck
    from zhiziagent_core_sdk import PlatformPrincipal

_FORMATS = {
    "image/png": (".png", b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": (".jpg", b"\xff\xd8\xff"),
    "application/pdf": (".pdf", b"%PDF-"),
}
_MAX_RESPONSE = 4 * 1024 * 1024
_TIMEOUT = 30


@dataclass(frozen=True)
class OcrConfig:
    url: str = field(default="", repr=False)
    api_key: str = field(default="", repr=False)
    _slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(2), init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self.url == self.api_key == "":
            return
        try:
            origin = urlsplit(self.url)
            if (
                not re.fullmatch(r"https?://[a-zA-Z0-9.\-:\[\]]+/?", self.url)
                or not origin.hostname
                or origin.port == 0
                or (
                    origin.scheme != "https"
                    and origin.hostname not in {"localhost", "127.0.0.1", "::1"}
                )
                or not re.fullmatch("[!-~]+", self.api_key)
            ):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("mailhub_ocr_config_invalid") from None

    @property
    def enabled(self) -> bool:
        return bool(self.url)


def _select(raw: bytes, index: int) -> tuple[str, bytes]:
    part = _extract(raw, index)
    if part.get("error") == "attachment_not_found":
        raise HTTPException(404, "attachment_not_found")
    if part.get("error") == "attachment_too_large":
        raise HTTPException(413, "attachment_too_large")
    mime = part["mime"]
    data = base64.b64decode(part["data"], validate=True)
    if mime not in _FORMATS or not data.startswith(_FORMATS[mime][1]):
        raise HTTPException(415, "ocr_unsupported")
    return mime, data


def _result(payload: Any, name: str, mime: str) -> dict[str, str]:
    # ParseCore echoes the multipart filename. A fresh name per request prevents
    # returning a cached or mismatched response to the wrong viewer.
    if (
        not isinstance(payload, dict)
        or payload.get("file_name") != name
        or payload.get("mime_type") != mime
        or not isinstance(payload.get("pages"), list)
        or payload.get("total_pages") != len(payload["pages"])
    ):
        raise ValueError
    parts = []
    incomplete = False
    for page in payload["pages"]:
        if not isinstance(page, dict) or not isinstance(page.get("text"), str):
            raise ValueError
        # ParseCore projects table blocks separately from page text.
        tables = page.get("tables_markdown", [])
        if not isinstance(tables, list) or not all(isinstance(item, str) for item in tables):
            raise ValueError
        value = _plain("\n\n".join([page["text"], *tables])).strip()
        if not value or page.get("ocr_error_reasons") or page.get("ocr_rejected"):
            incomplete = True
        if value:
            parts.append(value)
    text = "\n\n".join(parts)
    status = "partial" if incomplete else "extracted"
    if not text:
        status = "unreadable"
    elif len(text) > MAX_SOURCE_CHARS:
        status = "truncated"
    return {"status": status, "text": text[:MAX_SOURCE_CHARS]}


async def _recognize(
    config: OcrConfig, user: PlatformPrincipal, mime: str, data: bytes
) -> dict[str, str]:
    doc = "mail-" + uuid4().hex
    name = doc + _FORMATS[mime][0]
    tenant = hashlib.sha256(user.tenant_id.encode()).hexdigest()
    owner = hashlib.sha256(f"{tenant}:{user.user_id}".encode()).hexdigest()
    headers = {"x-api-key": config.api_key, "Accept-Encoding": "identity"}
    fields = {"enable_ocr": "true", "doc_id": doc, "tenant_id": tenant, "quota_key": owner}
    try:
        async with (
            asyncio.timeout(_TIMEOUT),
            httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=_TIMEOUT) as client,
            client.stream(
                "POST",
                config.url.rstrip("/") + "/v1/parse",
                headers=headers,
                data=fields,
                files={"file": (name, data, mime)},
            ) as response,
        ):
            if response.status_code == 413:
                raise HTTPException(413, "attachment_too_large")
            if response.status_code == 429:
                raise HTTPException(429, "ocr_busy")
            response.raise_for_status()
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_RESPONSE:
                    raise ValueError
                body.extend(chunk)
            return _result(json.loads(body), name, mime)
    except (TimeoutError, httpx.TimeoutException):
        raise HTTPException(504, "ocr_timeout") from None
    except (httpx.HTTPError, ValueError, RecursionError):
        raise HTTPException(502, "ocr_unavailable") from None


async def extract_attachment(
    detail: MailDetail,
    user: PlatformPrincipal,
    message_id: UUID,
    index: int,
    recheck: Recheck,
    config: OcrConfig,
) -> dict[str, Any]:
    if not config.enabled:
        raise HTTPException(503, "ocr_disabled")
    if index < 1:
        raise HTTPException(404, "attachment_not_found")
    if config._slots.locked():
        raise HTTPException(429, "ocr_busy")
    async with config._slots:
        # _fetch verifies the viewer and full connection revision before and
        # after IMAP and MIME extraction, immediately before the outbound call.
        (mime, data), row = await detail._fetch(
            user, message_id, recheck, lambda raw, row: (_select(raw, index), row)
        )
        result = await _recognize(config, user, mime, data)
        await recheck()
        if await detail._lookup(user, message_id) != row:
            raise HTTPException(409, "connection_changed")
        return {"index": index, **result}
