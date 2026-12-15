"""Read a source email associated with a persisted resume-screening result."""

from __future__ import annotations

import asyncio
import base64
import binascii
from email import policy
from email.parser import BytesParser
from typing import Any

from mailhub.connectors.imap_inventory import ImapInventoryError
from mailhub.mime import MAX_MESSAGE_BYTES, extract_message
from local_host.attachment_parser import needs_parse, parse_mail

from local_host.screening_store import cache_identity
from local_host.resume_screening import ScreeningError, ScreeningService, cache_key

MAX_HTML_BODY_BYTES = 512 * 1024
MAX_INLINE_IMAGE_BYTES = 256 * 1024
MAX_INLINE_IMAGES_BYTES = 1024 * 1024
MAX_INLINE_IMAGE_COUNT = 32
_INLINE_IMAGE_MIMES = {
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _mail_not_found() -> ScreeningError:
    return ScreeningError("screening_message_not_found")


def _authorized_source(
    service: ScreeningService,
    job_id: str,
    result_id: str,
) -> tuple[dict[str, Any], str, int, str]:
    job = service.store.job(job_id)
    if not isinstance(job, dict):
        raise ScreeningError("screening_job_not_found")

    results = job.get("results")
    if not isinstance(results, list):
        raise _mail_not_found()
    result = next(
        (
            item
            for item in results
            if isinstance(item, dict) and item.get("id") == result_id
        ),
        None,
    )
    if result is None:
        raise _mail_not_found()

    account = service.store.config("account")
    job_email = job.get("account_email")
    account_email = account.get("email_address") if isinstance(account, dict) else None
    if (
        not isinstance(job_email, str)
        or not isinstance(account_email, str)
        or job_email.strip().casefold() != account_email.strip().casefold()
    ):
        raise ScreeningError("screening_account_changed")
    assert isinstance(account, dict)

    source = result.get("source")
    folder = source.get("folder") if isinstance(source, dict) else None
    uid = source.get("uid") if isinstance(source, dict) else None
    if not isinstance(folder, str) or type(uid) is not int or uid < 1:
        raise _mail_not_found()
    allowed_folders = {
        item.get("folder_ref")
        for item in account.get("folders", [])
        if isinstance(item, dict) and isinstance(item.get("folder_ref"), str)
    }
    if folder not in allowed_folders:
        raise _mail_not_found()

    coverage = job.get("coverage")
    if not isinstance(coverage, list):
        raise _mail_not_found()
    matching = [
        item
        for item in coverage
        if isinstance(item, dict) and item.get("folder") == folder
    ]
    validities = {
        str(item.get("uid_validity"))
        for item in matching
        if isinstance(item.get("uid_validity"), (str, int))
        and str(item.get("uid_validity")).isdigit()
    }
    if len(validities) != 1:
        raise _mail_not_found()
    return account, folder, uid, validities.pop()


def _parsed_cache_key(account_email: str, folder: str, validity: str, uid: int) -> str:
    return cache_key("message", account_email, folder, validity, uid)


def _raw_cache_key(account_email: str, folder: str, validity: str, uid: int) -> str:
    return cache_key("message_raw", account_email, folder, validity, uid)


def _cached_raw(service: ScreeningService, key: str) -> bytes | None:
    cached = service.store.cached(key)
    if cached is None:
        return None
    if not isinstance(cached, dict):
        raise ScreeningError("screening_mail_cache_invalid")
    encoded = cached.get("raw_base64")
    if not isinstance(encoded, str) or len(encoded) > 4 * (
        (MAX_MESSAGE_BYTES + 2) // 3
    ):
        raise ScreeningError("screening_mail_cache_invalid")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ScreeningError("screening_mail_cache_invalid") from None
    if not raw or len(raw) > MAX_MESSAGE_BYTES:
        raise ScreeningError("screening_mail_cache_invalid")
    return raw


def _cache_raw(service: ScreeningService, key: str, raw: bytes) -> None:
    service.store.cache(key, {"raw_base64": base64.b64encode(raw).decode("ascii")})


async def _load_raw(
    service: ScreeningService,
    account: dict[str, Any],
    folder: str,
    validity: str,
    uid: int,
) -> bytes:
    email_address = account["email_address"]
    key = _raw_cache_key(cache_identity(account), folder, validity, uid)
    cached = _cached_raw(service, key)
    if cached is not None:
        return cached

    if (
        not isinstance(account.get("credential_ref"), str)
        or not account["credential_ref"]
    ):
        raise ScreeningError("mailbox_credential_unavailable")
    credential = service.credential(account)
    username = credential.get("username")
    if (
        not isinstance(username, str)
        or username.strip().casefold() != email_address.strip().casefold()
    ):
        raise ScreeningError("screening_account_changed")
    try:
        reader = service.reader(account)
        raw = await asyncio.to_thread(
            reader.fetch_by_uid,
            credential,
            folder,
            validity,
            uid,
            max_bytes=MAX_MESSAGE_BYTES,
        )
    except ImapInventoryError as exc:
        if exc.code in {"imap_uidvalidity_changed", "imap_message_not_returned"}:
            raise _mail_not_found() from None
        if exc.code == "imap_message_too_large":
            raise ScreeningError("screening_mail_too_large") from None
        raise ScreeningError("screening_mail_unavailable") from None
    except ScreeningError:
        raise
    except Exception:
        raise ScreeningError("screening_mail_unavailable") from None
    if not isinstance(raw, bytes) or not raw:
        raise _mail_not_found()
    if len(raw) > MAX_MESSAGE_BYTES:
        raise ScreeningError("screening_mail_too_large")
    if account != service.store.config("account"):
        raise ScreeningError("screening_account_changed")
    _cache_raw(service, key, raw)
    return raw


async def _extract_cached_or_raw(
    service: ScreeningService, key: str, raw: bytes
) -> dict[str, Any]:
    parsed = service.store.cached(key)
    if needs_parse(service, parsed):
        try:
            parsed = await asyncio.to_thread(parse_mail, service, raw)
        except Exception:
            raise ScreeningError("screening_mail_unavailable") from None
        if not isinstance(parsed, dict):
            raise ScreeningError("screening_mail_unavailable")
        service.store.cache(key, parsed)
    if not isinstance(parsed, dict):
        raise ScreeningError("screening_mail_cache_invalid")
    if not isinstance(parsed.get("body_text"), str):
        raise ScreeningError("screening_mail_cache_invalid")
    if not isinstance(parsed.get("attachments", []), list):
        raise ScreeningError("screening_mail_cache_invalid")
    if not isinstance(parsed.get("issues", []), list):
        raise ScreeningError("screening_mail_cache_invalid")
    return parsed


def _raw_to_header(raw: bytes) -> tuple[str, str, str]:
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    except Exception:
        return "", "", ""
    return (
        str(message.get("Subject", "")),
        str(message.get("From", "")),
        str(message.get("To", "")),
    )


def _content_id(part: Any) -> str:
    try:
        value = part.get("Content-ID")
        content_id = str(value).strip() if value is not None else ""
    except Exception:
        return ""
    if content_id.startswith("<") and content_id.endswith(">"):
        content_id = content_id[1:-1].strip()
    if (
        not content_id
        or len(content_id) > 512
        or any(ord(char) < 32 or ord(char) == 127 for char in content_id)
    ):
        return ""
    return content_id


def _payload_bytes(part: Any) -> bytes:
    try:
        payload = part.get_payload(decode=True)
    except Exception:
        return b""
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8", errors="replace")
    return b""


def _decode_html_part(part: Any) -> tuple[str, list[str]]:
    issues: list[str] = []
    data = _payload_bytes(part)
    if len(data) > MAX_HTML_BODY_BYTES:
        return "", ["screening_html_body_size_limit"]

    try:
        charset = part.get_content_charset() or "utf-8"
    except Exception:
        charset = "utf-8"
        issues.append("screening_html_charset_invalid")
    try:
        html = data.decode(charset, errors="strict")
    except LookupError:
        issues.append("screening_html_charset_unknown")
        html = data.decode("utf-8", errors="replace")
    except UnicodeDecodeError:
        normalized_charset = charset.lower().replace("_", "-")
        if normalized_charset in {"gb2312", "gb-2312", "gbk"}:
            try:
                html = data.decode("gb18030", errors="strict")
            except UnicodeDecodeError:
                html = data.decode(charset, errors="replace")
                issues.append("screening_html_decode_replacement")
        else:
            html = data.decode(charset, errors="replace")
            issues.append("screening_html_decode_replacement")

    if len(html.encode("utf-8")) > MAX_HTML_BODY_BYTES:
        return "", [*issues, "screening_html_body_size_limit"]
    return html, issues


def _is_attached_part(part: Any) -> bool:
    try:
        return part.get_content_disposition() == "attachment"
    except Exception:
        return False


def _related_container(message: Any, target: Any) -> Any | None:
    """Find the nearest multipart/related ancestor without entering forwarded mail."""

    def visit(part: Any, related: Any | None) -> Any | None:
        if part is target:
            return related
        try:
            if _is_attached_part(part) or part.get_content_maintype() != "multipart":
                return None
            current = (
                part if part.get_content_subtype().lower() == "related" else related
            )
            children = list(part.iter_parts())
        except Exception:
            return None
        for child in children:
            found = visit(child, current)
            if found is not None:
                return found
        return None

    return visit(message, None)


def _related_root(related: Any) -> Any | None:
    try:
        children = list(related.iter_parts())
        if not children:
            return None
        start = related.get_param("start")
    except Exception:
        return None
    if isinstance(start, str):
        normalized_start = start.strip()
        if normalized_start.startswith("<") and normalized_start.endswith(">"):
            normalized_start = normalized_start[1:-1].strip()
        for child in children:
            if _content_id(child) == normalized_start:
                return child
    return children[0]


def _collect_related_images(
    related: Any, root: Any
) -> tuple[dict[str, str], list[str]]:
    images: dict[str, str] = {}
    issues: list[str] = []
    total_bytes = 0

    def visit(part: Any) -> None:
        nonlocal total_bytes
        if _is_attached_part(part):
            return
        try:
            if part.get_content_maintype() == "multipart":
                if part.get_content_subtype().lower() == "related":
                    nested_root = _related_root(part)
                    if nested_root is not None:
                        for child in part.iter_parts():
                            if child is not nested_root:
                                visit(child)
                else:
                    for child in part.iter_parts():
                        visit(child)
                return
            mime = part.get_content_type().lower()
        except Exception:
            return
        if mime not in _INLINE_IMAGE_MIMES:
            return
        content_id = _content_id(part)
        if not content_id or content_id in images:
            return
        if len(images) >= MAX_INLINE_IMAGE_COUNT:
            if "screening_inline_image_limit" not in issues:
                issues.append("screening_inline_image_limit")
            return
        data = _payload_bytes(part)
        if not data:
            return
        if (
            len(data) > MAX_INLINE_IMAGE_BYTES
            or total_bytes + len(data) > MAX_INLINE_IMAGES_BYTES
        ):
            if "screening_inline_image_size_limit" not in issues:
                issues.append("screening_inline_image_size_limit")
            return
        total_bytes += len(data)
        encoded = base64.b64encode(data).decode("ascii")
        images[content_id] = f"data:{mime};base64,{encoded}"

    try:
        for child in related.iter_parts():
            if child is not root:
                visit(child)
    except Exception:
        issues.append("screening_inline_image_scan_incomplete")
    return images, issues


def _extract_html_presentation(
    raw: bytes,
) -> tuple[str | None, dict[str, str], list[str]]:
    """Return the selected HTML body and its bounded multipart/related images."""

    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        part = message.get_body(preferencelist=("html",))
    except Exception:
        return None, {}, ["screening_html_body_unreadable"]
    if part is None or _is_attached_part(part):
        return None, {}, []
    try:
        if part.get_content_type().lower() != "text/html" or part.get_filename():
            return None, {}, []
    except Exception:
        return None, {}, ["screening_html_body_unreadable"]

    html, issues = _decode_html_part(part)
    if not html and "screening_html_body_size_limit" in issues:
        return None, {}, issues

    related = _related_container(message, part)
    if related is None:
        return html, {}, issues
    root = _related_root(related)
    if root is None:
        return html, {}, issues
    images, image_issues = _collect_related_images(related, root)
    issues.extend(image_issues)
    return html, images, issues


def _text(value: object, fallback: str = "") -> str:
    return value if isinstance(value, str) else fallback


def _is_truncated(issues: list[str], attachments: list[dict[str, Any]]) -> bool:
    if any(
        "truncat" in issue.casefold() or "limit" in issue.casefold() for issue in issues
    ):
        return True
    return any(item.get("status") == "truncated" for item in attachments)


async def read_mail(
    service: ScreeningService,
    job_id: str,
    result_id: str,
) -> dict[str, Any]:
    """Return bounded plain text plus the source HTML body for a saved result."""

    account, folder, uid, validity = _authorized_source(service, job_id, result_id)
    parsed_key = _parsed_cache_key(cache_identity(account), folder, validity, uid)
    raw = await _load_raw(service, account, folder, validity, uid)
    parsed = await _extract_cached_or_raw(service, parsed_key, raw)
    result = await present_message(raw, parsed)
    if account != service.store.config("account"):
        raise ScreeningError("screening_account_changed")
    return result


async def present_message(
    raw: bytes,
    parsed: dict[str, Any] | None = None,
    *,
    service: ScreeningService | None = None,
    scope: str = "",
) -> dict[str, Any]:
    """Same bounded presentation for every already-authorized RFC 5322 source."""
    current = service.store.config("account") if service else None
    if parsed is None and service:
        parsed = await asyncio.to_thread(parse_mail, service, raw, scope)
    message: dict[str, Any] = (
        parsed if parsed is not None else await asyncio.to_thread(extract_message, raw)
    )
    body_html, inline_images, html_issues = await asyncio.to_thread(
        _extract_html_presentation, raw
    )
    if service and current != service.store.config("account"):
        raise ScreeningError("screening_account_changed")
    raw_subject, raw_sender, raw_to = _raw_to_header(raw)
    attachments = [
        {
            "name": _text(item.get("name")),
            "mime": _text(item.get("mime"), "application/octet-stream"),
            "text": _text(item.get("text")),
            "status": _text(item.get("status"), "unsupported"),
            **{
                k: item[k] for k in ("pages", "tables", "engine", "inline") if k in item
            },
        }
        for item in message.get("attachments", [])
        if isinstance(item, dict)
    ]
    issues = list(
        dict.fromkeys(
            [item for item in message.get("issues", []) if isinstance(item, str)]
            + html_issues
        )
    )
    return {
        "subject": _text(message.get("subject")) or raw_subject,
        "sender": _text(message.get("sender")) or raw_sender,
        "to": raw_to,
        "date": _text(message.get("date")),
        "body_text": message["body_text"],
        "body_html": body_html,
        "inline_images": inline_images,
        "attachments": attachments,
        "issues": list(dict.fromkeys(issues)),
        "truncated": _is_truncated(issues, attachments),
    }


async def raw_mail(
    service: ScreeningService,
    job_id: str,
    result_id: str,
) -> bytes:
    """Return the complete bounded RFC 5322 source for a saved result."""

    account, folder, uid, validity = _authorized_source(service, job_id, result_id)
    return await _load_raw(service, account, folder, validity, uid)
