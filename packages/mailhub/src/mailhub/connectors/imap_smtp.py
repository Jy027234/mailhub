"""TLS IMAP/SMTP adapter with bounded MIME parsing.

The adapter accepts only short-lived credential material supplied by
CredentialBrokerPort.  It never persists credentials and returns normalized
Provider DTOs to the application layer.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import imaplib
import json
import random
import re
import smtplib
import ssl
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from uuid import uuid4

from mailhub.connectors.endpoints import smtp_endpoint
from mailhub.connectors.imap_inventory import ImapInventoryError, connect_imap
from mailhub.domain import MailboxConnection, ProviderName, outbound_internet_message_id
from mailhub.errors import OutcomeUnknownError, ProviderFailureError, ValidationError
from mailhub.mime import MAX_MESSAGE_BYTES, extract_parsed_message
from mailhub.ports import (
    ProviderCapabilities,
    ProviderConnector,
    ProviderMessage,
    ProviderSendReceipt,
    ProviderSendRequest,
    ProviderSyncFilter,
    ProviderSyncPage,
)


class ImapSmtpConnector(ProviderConnector):
    """Provider adapter for common TLS IMAP plus SMTP accounts."""

    def __init__(
        self,
        *,
        imap_host: str,
        smtp_host: str | None = None,
        imap_port: int = 993,
        smtp_port: int = 465,
        folder: str = "INBOX",
        timeout_seconds: float = 30.0,
        send_enabled: bool = False,
        max_send_bytes: int = 10 * 1024 * 1024,
        max_connections: int = 2,
        retry_attempts: int = 3,
        retry_backoff_seconds: float = 0.25,
    ) -> None:
        if not 1 <= imap_port <= 65535 or not 1 <= smtp_port <= 65535:
            raise ValueError("port_invalid")
        if not 0.1 <= timeout_seconds <= 120:
            raise ValueError("timeout_invalid")
        if not 1 <= max_connections <= 16:
            raise ValueError("max_connections_invalid")
        if not 1 <= retry_attempts <= 5:
            raise ValueError("retry_attempts_invalid")
        if not 0.01 <= retry_backoff_seconds <= 30:
            raise ValueError("retry_backoff_invalid")
        if not 64 * 1024 <= max_send_bytes <= 64 * 1024 * 1024:
            raise ValueError("max_send_bytes_invalid")
        self.imap_host = _host(imap_host, "imap_host")
        self.smtp_host = _host(smtp_host, "smtp_host") if smtp_host else None
        if send_enabled and not self.smtp_host:
            raise ValueError("smtp_host_invalid")
        self.imap_port = imap_port
        self.smtp_port = smtp_port
        self.folder = _text(folder, "folder", 200)
        self.timeout_seconds = timeout_seconds
        self.send_enabled = send_enabled
        self.max_send_bytes = max_send_bytes
        self.max_connections = max_connections
        self.retry_attempts = retry_attempts
        self.retry_backoff_seconds = retry_backoff_seconds
        self._connection_gate = asyncio.Semaphore(max_connections)

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=ProviderName.IMAP_SMTP,
            authorization_modes=("oauth2", "application_password"),
            supports_push=False,
            supports_incremental=True,
            supports_backfill=True,
            supports_draft=False,
            supports_send=self.send_enabled,
            supports_labels=True,
            # Attachment refs are retained for host review, but this connector
            # does not yet hydrate governed objects into MIME parts.
            supports_attachments=False,
            supports_search=False,
            notes=(
                "TLS required",
                "UIDVALIDITY cursor",
                "SMTP send requires explicit enable and application-password credential",
                f"outbound message limit {self.max_send_bytes} bytes",
            ),
        )

    async def sync(
        self,
        connection: MailboxConnection,
        *,
        cursor: str | None,
        limit: int,
        credential: Mapping[str, str],
        sync_filter: ProviderSyncFilter | None = None,
    ) -> ProviderSyncPage:
        if connection.provider is not ProviderName.IMAP_SMTP:
            raise ValueError("imap_connection_required")
        if not 1 <= limit <= 100:
            raise ValueError("limit_invalid")
        async with self._connection_gate:
            last_error: ProviderFailureError | None = None
            for attempt in range(self.retry_attempts):
                try:
                    if sync_filter is None:
                        return await asyncio.to_thread(
                            self._sync_blocking,
                            credential,
                            cursor,
                            limit,
                            connection.email_address,
                        )
                    return await asyncio.to_thread(
                        self._sync_blocking,
                        credential,
                        cursor,
                        limit,
                        connection.email_address,
                        sync_filter,
                    )
                except ProviderFailureError as exc:
                    last_error = exc
                    if not _retryable_sync_error(exc.message) or attempt + 1 >= self.retry_attempts:
                        raise
                    delay = min(
                        30.0,
                        self.retry_backoff_seconds * (2**attempt) * random.uniform(0.8, 1.2),
                    )
                    await asyncio.sleep(delay)
            assert last_error is not None
            raise last_error

    async def send(
        self,
        request: ProviderSendRequest,
        *,
        credential: Mapping[str, str],
    ) -> ProviderSendReceipt:
        if not self.send_enabled:
            raise ProviderFailureError("smtp_send_capability_disabled")
        try:
            return await asyncio.to_thread(self._send_blocking, request, credential)
        except (TimeoutError, OSError, smtplib.SMTPException) as exc:
            raise OutcomeUnknownError("smtp_outcome_unknown") from exc

    async def health_check(self, connection: MailboxConnection) -> Mapping[str, object]:
        return {
            "provider": connection.provider.value,
            "status": "configured",
            "imap_host": self.imap_host,
            "smtp_host": self.smtp_host,
        }

    def _sync_blocking(
        self,
        credential: Mapping[str, str],
        cursor: str | None,
        limit: int,
        mailbox_address: str,
        sync_filter: ProviderSyncFilter | None = None,
    ) -> ProviderSyncPage:
        active_filter = sync_filter or ProviderSyncFilter(folder_ref=self.folder)
        if active_filter.label_refs:
            # IMAP keyword semantics are not portable across providers.  Do
            # not silently broaden a bounded backfill when a server-specific
            # label mapping has not been certified.
            raise ProviderFailureError("imap_label_filter_unsupported")
        client: imaplib.IMAP4_SSL | None = None
        try:
            client = connect_imap(self.imap_host, self.imap_port, credential, self.timeout_seconds)
            capability_names = _capability_names(client)
            # CONDSTORE must be negotiated *before* SELECT: a server only adds
            # HIGHESTMODSEQ to the SELECT response once the extension is in
            # effect for the session, so negotiating afterwards would silently
            # pin every sync to UID-only pagination.
            condstore = _condstore_enabled(client, capability_names)
            status, select_data = client.select(active_filter.folder_ref, readonly=True)
            if status != "OK":
                raise ProviderFailureError("imap_select_failed")
            uid_validity = _uid_validity(client, select_data)
            highest_modseq = _highest_modseq(client) if condstore else None
            saved_cursor = _parse_cursor_state(cursor)
            reset_required = bool(cursor and saved_cursor.uid_validity != uid_validity)
            if reset_required:
                saved_cursor = _ImapCursor()
            last_uid = saved_cursor.uid
            saved_modseq = saved_cursor.modseq
            criteria: list[str] = []
            if saved_cursor.phase == "baseline":
                criteria.append(f"UID {(last_uid or 0) + 1}:*")
            elif saved_cursor.phase == "changes":
                assert saved_modseq is not None
                criteria.extend((f"MODSEQ {saved_modseq + 1}", f"UID {(last_uid or 0) + 1}:*"))
            elif saved_modseq is not None and highest_modseq is not None:
                criteria.append(f"MODSEQ {saved_modseq + 1}")
            elif last_uid is None:
                criteria.append("ALL")
            else:
                criteria.append(f"UID {last_uid + 1}:*")
            if active_filter.received_after is not None:
                criteria.append(f"SINCE {_imap_date(active_filter.received_after)}")
            if active_filter.received_before is not None:
                criteria.append(f"BEFORE {_imap_date(active_filter.received_before)}")
            search_status, search_data = client.uid("search", "", *criteria)
            if search_status != "OK":
                raise ProviderFailureError("imap_search_failed")
            found_uids = sorted(
                {int(item) for item in (search_data[0] or b"").split() if item.isdigit()}
            )
            # IMAP ranges are bidirectional. If N > the last existing UID,
            # UID N:* can still return that last message. MODSEQ-only searches
            # intentionally include older messages whose flags have changed.
            if last_uid is not None and any(key.startswith("UID ") for key in criteria):
                found_uids = [uid for uid in found_uids if uid > last_uid]
            if saved_cursor.phase == "baseline" and saved_cursor.bound_uid is not None:
                found_uids = [uid for uid in found_uids if uid <= saved_cursor.bound_uid]
            uids = found_uids[:limit]
            messages: list[ProviderMessage] = []
            for uid in uids:
                fetch_status, fetch_data = client.uid("fetch", str(uid), "(UID BODY.PEEK[])")
                if fetch_status != "OK":
                    raise ProviderFailureError("imap_fetch_failed")
                raw_message = _extract_rfc822(fetch_data)
                if len(raw_message) > MAX_MESSAGE_BYTES:
                    # Never advance the cursor past an unfetched message: a
                    # silent skip would drop it from every future incremental
                    # pass.  Fail the batch so an operator can widen the bound
                    # or exclude the folder deliberately.
                    raise ProviderFailureError("imap_message_too_large")
                messages.append(
                    _parse_message(
                        raw_message,
                        uid_validity,
                        uid,
                        active_filter.folder_ref,
                        fallback_recipient=mailbox_address,
                    )
                )
            next_cursor = _next_sync_cursor(
                uid_validity=uid_validity,
                previous=saved_cursor,
                found_uids=found_uids,
                page_uids=uids,
                highest_modseq=highest_modseq,
            )
            return ProviderSyncPage(
                messages=tuple(messages),
                next_cursor=next_cursor,
                provider_cursor_kind="imap_uidvalidity_uid",
                provider_request_id=f"imap-sync-{uuid4()}",
                reset_required=reset_required,
            )
        except ImapInventoryError as exc:
            raise ProviderFailureError(exc.code) from exc
        except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
            raise ProviderFailureError("imap_provider_unavailable") from exc
        finally:
            if client is not None:
                with suppress(imaplib.IMAP4.error, OSError):
                    client.logout()

    def _send_blocking(
        self,
        request: ProviderSendRequest,
        credential: Mapping[str, str],
    ) -> ProviderSendReceipt:
        username = _credential(credential, "username")
        password = credential.get("password")
        if not password:
            raise ProviderFailureError("smtp_password_required")
        message = EmailMessage()
        message["From"] = username
        message["To"] = ", ".join(request.recipient_addresses)
        if request.cc_addresses:
            message["Cc"] = ", ".join(request.cc_addresses)
        if request.bcc_addresses:
            message["Bcc"] = ", ".join(request.bcc_addresses)
        message["Subject"] = request.subject
        message["Message-ID"] = outbound_internet_message_id(request.operation_id)
        if request.in_reply_to_message_ref:
            message["In-Reply-To"] = request.in_reply_to_message_ref
            message["References"] = request.in_reply_to_message_ref
        message.set_content(request.body_text)
        # The outbound bound is enforced before a connection is opened: a message
        # that can never be accepted must not reach the provider, and the refusal
        # is deliberately non-retryable so the outbox cannot loop on it.
        if len(message.as_bytes()) > self.max_send_bytes:
            raise ValidationError("smtp_message_too_large")
        try:
            host, port = smtp_endpoint(username, self.smtp_host or "", self.smtp_port)
        except ValueError as exc:
            raise ProviderFailureError(str(exc)) from exc
        with smtplib.SMTP_SSL(
            host, port, timeout=self.timeout_seconds, context=ssl.create_default_context()
        ) as client:
            client.login(username, password)
            client.send_message(message)
        return ProviderSendReceipt(
            provider_message_ref=message["Message-ID"],
            provider_thread_ref=request.thread_ref,
            accepted_at=datetime.now(UTC),
            provider_request_id=f"smtp-{uuid4()}",
            idempotency_key=request.idempotency_key,
            content_sha256=request.content_sha256,
        )


def _parse_message(
    raw: bytes,
    uid_validity: str,
    uid: int,
    folder: str,
    fallback_recipient: str | None = None,
) -> ProviderMessage:
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    sender = _first_address(parsed.get("From", ""))
    if not sender:
        # The envelope sender is the authoritative fallback when the From
        # header is absent or unparseable.
        sender = _first_address(parsed.get("Return-Path", ""))
    recipients = tuple(address for _, address in getaddresses(parsed.get_all("To", [])) if address)
    if not recipients and fallback_recipient:
        # A message delivered to the connected mailbox is a recipient by
        # definition, even when the To header is empty (BCC distribution is
        # common in business mail).  Normalize it like any other address.
        normalized = fallback_recipient.strip().casefold()
        if normalized:
            recipients = (normalized,)
    cc_addresses = tuple(
        address for _, address in getaddresses(parsed.get_all("Cc", [])) if address
    )
    bcc_addresses = tuple(
        address for _, address in getaddresses(parsed.get_all("Bcc", [])) if address
    )
    reply_to_addresses = tuple(
        address for _, address in getaddresses(parsed.get_all("Reply-To", [])) if address
    )
    if not sender or not recipients:
        raise ProviderFailureError("imap_message_address_missing")
    extracted = extract_parsed_message(parsed, preserve_plain=True)
    body = extracted["body_text"] or "[body_not_readable]"
    attachments = tuple(extracted["attachments"])
    message_id = parsed.get("Message-ID")
    references = (
        parsed.get("References")
        or parsed.get("In-Reply-To")
        or message_id
        or f"subject:{parsed.get('Subject', '')}"
    )
    subject = _decode_header(parsed.get("Subject", "(no subject)"))
    received = _parse_date(parsed.get("Date"))
    return ProviderMessage(
        provider_message_ref=f"{folder}:{uid_validity}:{uid}",
        provider_thread_ref=references.split()[0],
        internet_message_id=message_id,
        sender_address=sender,
        recipient_addresses=recipients,
        subject=subject,
        received_at=received,
        body_text=body,
        body_object_ref=None,
        content_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        folder_ref=folder,
        attachment_count=min(100, len(attachments)),
        attachments=attachments,
        parse_issues=tuple(extracted["issues"]),
        cc_addresses=tuple(address.lower() for address in cc_addresses),
        bcc_addresses=tuple(address.lower() for address in bcc_addresses),
        reply_to_addresses=tuple(address.lower() for address in reply_to_addresses),
    )


def _imap_date(value: datetime) -> str:
    """Format a UTC date for the portable IMAP SINCE/BEFORE criteria."""

    return value.astimezone(UTC).strftime("%d-%b-%Y")


def _extract_rfc822(fetch_data: list[object]) -> bytes:
    expected_length: int | None = None
    payload: bytes | None = None
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes):
            metadata = item[0]
            if isinstance(metadata, bytes):
                match = re.search(rb"\{(\d+)\}\)?\s*$", metadata)
                if match:
                    expected_length = int(match.group(1))
            payload = item[1]
            break
    if payload is not None:
        if expected_length is not None and len(payload) != expected_length:
            raise ProviderFailureError("imap_fetch_partial")
        return payload
    raise ProviderFailureError("imap_rfc822_missing")


def _first_text(value: list[bytes] | tuple[bytes, ...] | object) -> str:
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, bytes) and item.isdigit():
                return item.decode("ascii")
    return "0"


def _uid_validity(client: imaplib.IMAP4_SSL, select_data: object) -> str:
    """Read the server UIDVALIDITY response code; never use message count.

    Modern imaplib ``response("UIDVALIDITY")`` returns ``(code, data)`` where
    the first element is the response code itself (``"UIDVALIDITY"``) rather
    than the historical ``"OK"`` tag, so the data payload is the only reliable
    signal.  A missing or empty response code fails closed.
    """

    try:
        _status, data = client.response("UIDVALIDITY")
    except (imaplib.IMAP4.error, OSError):
        _status, data = "", None
    del _status
    if isinstance(data, (list, tuple)):
        value = _first_text(data)
        if value != "0":
            return value
    # ``select`` data is normally the message count, not UIDVALIDITY.  Do not
    # treat that count as a cursor; a server that withholds the response code
    # is unsupported until a conformance adapter can obtain it safely.
    del select_data
    raise ProviderFailureError("imap_uidvalidity_missing")


def _last_uid(cursor: str | None, uid_validity: str) -> int | None:
    saved_validity, saved_uid, _ = _parse_cursor(cursor)
    if saved_validity != uid_validity:
        return None
    return saved_uid


def _same_uidvalidity(cursor: str | None, uid_validity: str) -> bool:
    saved_validity, _, _ = _parse_cursor(cursor)
    return saved_validity == uid_validity


def _parse_cursor(cursor: str | None) -> tuple[str | None, int | None, int | None]:
    parsed = _parse_cursor_state(cursor)
    return parsed.uid_validity, parsed.uid, parsed.modseq


@dataclass(frozen=True, slots=True)
class _ImapCursor:
    uid_validity: str | None = None
    uid: int | None = None
    modseq: int | None = None
    phase: str | None = None
    bound_uid: int | None = None
    target_modseq: int | None = None


def _parse_cursor_state(cursor: str | None) -> _ImapCursor:
    if not cursor:
        return _ImapCursor()
    if len(cursor) > 4096:
        raise ProviderFailureError("imap_cursor_invalid")
    if cursor.startswith("imap1."):
        encoded = cursor.removeprefix("imap1.")
        try:
            payload = base64.b64decode(
                encoded + "=" * (-len(encoded) % 4),
                altchars=b"-_",
                validate=True,
            )
            value = json.loads(payload)
            if not isinstance(value, dict) or set(value) != {"v", "u", "m", "p", "b", "t"}:
                raise ValueError
            validity = value["v"]
            uid = value["u"]
            modseq = value["m"]
            phase = value["p"]
            bound_uid = value["b"]
            target_modseq = value["t"]
            if not isinstance(validity, str) or not validity.isdigit():
                raise ValueError
            if uid is not None and (type(uid) is not int or uid < 0):
                raise ValueError
            if modseq is not None and (type(modseq) is not int or modseq < 0):
                raise ValueError
            if phase not in {"baseline", "changes"}:
                raise ValueError
            if bound_uid is not None and (type(bound_uid) is not int or bound_uid < 0):
                raise ValueError
            if target_modseq is not None and (type(target_modseq) is not int or target_modseq < 0):
                raise ValueError
            if (phase == "baseline" and bound_uid is None) or (
                phase == "changes"
                and (modseq is None or target_modseq is None or bound_uid is None)
            ):
                raise ValueError
            return _ImapCursor(validity, uid, modseq, phase, bound_uid, target_modseq)
        except (ValueError, TypeError, json.JSONDecodeError):
            raise ProviderFailureError("imap_cursor_invalid") from None

    parts = cursor.split(":")
    if len(parts) not in {2, 3} or not parts[0].isdigit():
        raise ProviderFailureError("imap_cursor_invalid")
    try:
        uid = int(parts[1])
        modseq = int(parts[2]) if len(parts) == 3 else None
    except (TypeError, ValueError):
        raise ProviderFailureError("imap_cursor_invalid") from None
    if uid < 0 or (modseq is not None and modseq < 0):
        raise ProviderFailureError("imap_cursor_invalid")
    return _ImapCursor(parts[0], uid, modseq)


def _next_sync_cursor(
    *,
    uid_validity: str,
    previous: _ImapCursor,
    found_uids: list[int],
    page_uids: list[int],
    highest_modseq: int | None,
) -> str:
    last_uid = max(previous.uid or 0, max(page_uids, default=0))

    if previous.phase == "baseline":
        assert previous.bound_uid is not None
        if len(found_uids) > len(page_uids):
            return _encode_cursor(
                uid_validity,
                last_uid,
                previous.modseq,
                phase="baseline",
                bound_uid=previous.bound_uid,
                target_modseq=previous.target_modseq,
            )
        return _encode_cursor(
            uid_validity,
            max(last_uid, previous.bound_uid),
            previous.target_modseq,
        )

    if previous.phase == "changes":
        assert (
            previous.modseq is not None
            and previous.target_modseq is not None
            and previous.bound_uid is not None
        )
        if len(found_uids) > len(page_uids):
            return _encode_cursor(
                uid_validity,
                last_uid,
                previous.modseq,
                phase="changes",
                bound_uid=previous.bound_uid,
                target_modseq=previous.target_modseq,
            )
        return _encode_cursor(
            uid_validity,
            max(previous.bound_uid, last_uid, max(found_uids, default=0)),
            previous.target_modseq,
        )

    if previous.uid is None:
        if len(found_uids) > len(page_uids) and found_uids:
            return _encode_cursor(
                uid_validity,
                last_uid,
                None,
                phase="baseline",
                bound_uid=max(found_uids),
                target_modseq=highest_modseq,
            )
        return _encode_cursor(
            uid_validity,
            max(last_uid, max(found_uids, default=0)),
            highest_modseq,
        )

    if previous.modseq is not None and highest_modseq is not None:
        target_modseq = max(previous.modseq, highest_modseq)
        if len(found_uids) > len(page_uids):
            return _encode_cursor(
                uid_validity,
                max(page_uids, default=0),
                previous.modseq,
                phase="changes",
                bound_uid=previous.uid or 0,
                target_modseq=target_modseq,
            )
        return _encode_cursor(
            uid_validity,
            max(last_uid, max(found_uids, default=0)),
            target_modseq,
        )

    return _encode_cursor(
        uid_validity,
        max(last_uid, max(found_uids, default=0)),
        previous.modseq,
    )


def _encode_cursor(
    uid_validity: str,
    uid: int,
    modseq: int | None,
    *,
    phase: str | None = None,
    bound_uid: int | None = None,
    target_modseq: int | None = None,
) -> str:
    if phase is None:
        cursor = f"{uid_validity}:{uid}"
        return f"{cursor}:{modseq}" if modseq is not None else cursor
    payload = json.dumps(
        {
            "v": uid_validity,
            "u": uid,
            "m": modseq,
            "p": phase,
            "b": bound_uid,
            "t": target_modseq,
        },
        separators=(",", ":"),
    ).encode("ascii")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"imap1.{encoded}"


def _capability_names(client: imaplib.IMAP4_SSL) -> frozenset[str]:
    try:
        status, data = client.capability()
    except (imaplib.IMAP4.error, OSError):
        return frozenset()
    if status != "OK" or not isinstance(data, (list, tuple)):
        return frozenset()
    values: set[str] = set()
    for item in data:
        if isinstance(item, bytes):
            values.update(token.decode("ascii", "ignore").upper() for token in item.split())
    return frozenset(values)


def _condstore_enabled(client: imaplib.IMAP4_SSL, capability_names: frozenset[str]) -> bool:
    """Decide whether MODSEQ criteria may be used on this session.

    A server only honours the MODSEQ search key while CONDSTORE is in effect,
    and sending it anyway would turn a sync into an error, so this fails closed.
    Three advertised shapes matter in practice:

    * CONDSTORE - in effect for the whole session (RFC 7162 3.1.3);
    * QRESYNC - implies CONDSTORE (RFC 7162 3.1.8);
    * ENABLE only - the server implements the extension but keeps it off until
      asked.  No server in the compatibility matrix currently behaves this way,
      so this branch is defensive: RFC 7162 lets a server require ENABLE, and a
      literal token check would silently pin such a server to UID-only
      pagination instead of reporting the loss.

    Anything else, including a rejected ENABLE, reports no CONDSTORE.
    """

    if "CONDSTORE" in capability_names or "QRESYNC" in capability_names:
        return True
    if "ENABLE" not in capability_names:
        return False
    enable = getattr(client, "enable", None)
    if enable is None:
        return False
    try:
        status, _data = enable("CONDSTORE")
    except (imaplib.IMAP4.error, OSError):
        return False
    return bool(status == "OK")


def _highest_modseq(client: imaplib.IMAP4_SSL) -> int | None:
    try:
        _status, data = client.response("HIGHESTMODSEQ")
    except (imaplib.IMAP4.error, OSError):
        return None
    del _status
    # Same modern-imaplib contract as UIDVALIDITY: the data payload decides.
    if not isinstance(data, (list, tuple)):
        return None
    value = _first_text(data)
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _retryable_sync_error(error_code: str) -> bool:
    return error_code in {
        "imap_provider_unavailable",
        "imap_select_failed",
        "imap_search_failed",
        "imap_fetch_failed",
        "imap_fetch_partial",
        "imap_rfc822_missing",
    }


def _parse_date(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return datetime.now(UTC)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def _decode_header(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))[:1000]
    except (LookupError, UnicodeError):
        return value[:1000]


def _first_address(value: str) -> str:
    return next((address for _, address in getaddresses([value]) if address), "").lower()


def _credential(credentials: Mapping[str, str], key: str) -> str:
    value = credentials.get(key)
    if not value or len(value) > 4096:
        raise ProviderFailureError(f"imap_{key}_missing")
    return value


def _host(value: str, field_name: str) -> str:
    return _text(value, field_name, 253).lower()


def _text(value: str, field_name: str, maximum: int) -> str:
    if not value.strip() or len(value) > maximum or any(ord(char) < 32 for char in value):
        raise ValueError(f"{field_name}_invalid")
    return value.strip()
