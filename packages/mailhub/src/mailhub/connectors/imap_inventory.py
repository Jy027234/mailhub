"""Read-only IMAP folder and message inventory helpers.

The sync connector is intentionally page-oriented.  This module supplies a
separate, explicit inventory path for workflows that need all provider-visible
headers and must report when the server exposes less than its own STATUS
count.  It never changes flags, folders, or messages.
"""

from __future__ import annotations

import base64
import imaplib
import re
import ssl
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from threading import Lock

from mailhub.connectors.endpoints import imap_endpoint
from mailhub.mime import MAX_MESSAGE_BYTES

_MAX_BATCH_SIZE = 500
_HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID IN-REPLY-TO REFERENCES)]"


class ImapInventoryError(RuntimeError):
    """Stable, secret-free failure code for read-only inventory operations."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class MailboxFolder:
    name: str
    folder_ref: str
    attributes: tuple[str, ...]
    delimiter: str | None
    selectable: bool


@dataclass(frozen=True, slots=True)
class MessageHeader:
    uid: int
    size_bytes: int | None
    subject: str
    from_address: str | None
    from_name: str | None
    date: datetime | None
    date_header: str | None
    message_id: str | None
    in_reply_to: str = ""
    references: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HeaderDelta:
    validity: str
    headers: tuple[MessageHeader, ...]
    total: int
    visible: int
    remaining: int
    missing: int


@dataclass(frozen=True, slots=True)
class MessageBody:
    uid: int
    raw_message: bytes | None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class MailboxPage:
    uid_validity: str
    messages: tuple[MessageBody, ...]
    has_more: bool
    known_total_count: int
    uid_search_count: int


@dataclass(frozen=True, slots=True)
class MailboxSnapshot:
    folder_ref: str
    uid_validity: str
    uid_next: int | None
    initial_status_message_count: int | None
    selected_exists_count: int
    uid_search_count: int
    headers_fetched_count: int
    headers: tuple[MessageHeader, ...]
    missing_uids: tuple[int, ...]
    status_after_message_count: int | None
    known_total_count: int
    complete: bool
    coverage_scope: str
    gaps: tuple[str, ...]


class BodySession:
    """One read-only login across bounded batches for a single mailbox scan."""

    def __init__(self, reader: ImapMailboxReader, credential: Mapping[str, str]) -> None:
        self.reader = reader
        self.credential = dict(credential)
        self.client: imaplib.IMAP4_SSL | None = None
        self.lock = Lock()
        self.closed = False

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.credential.clear()
            self._disconnect()

    def _disconnect(self) -> None:
        if self.client is not None:
            _logout(self.client)
            self.client = None

    def fetch(self, folder: str, validity: str, uids: Sequence[int]) -> tuple[MessageBody, ...]:
        if not 1 <= len(uids) <= 25 or any(type(uid) is not int or uid < 1 for uid in uids):
            raise ValueError("imap_uid_batch_invalid")
        mailbox = _folder_ref(folder)
        with self.lock:
            if self.closed:
                raise ImapInventoryError("imap_session_closed")
            reconnect = self.client is not None
            while True:
                if self.client is None:
                    self.client = self.reader._connect(self.credential)
                try:
                    _select_readonly(self.client, mailbox, validity)
                    return _fetch_bodies(self.client, uids, MAX_MESSAGE_BYTES)
                except ImapInventoryError:
                    self._disconnect()
                    raise
                except (imaplib.IMAP4.error, OSError) as exc:
                    self._disconnect()
                    if not reconnect:
                        raise ImapInventoryError("imap_body_fetch_failed") from exc
                    reconnect = False


class ImapMailboxReader:
    """Read-only IMAP inventory using UID searches and PEEK fetches."""

    def __init__(
        self,
        imap_host: str,
        *,
        imap_port: int = 993,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not 1 <= imap_port <= 65535:
            raise ValueError("imap_port_invalid")
        if not 0.1 <= timeout_seconds <= 120:
            raise ValueError("timeout_invalid")
        if not isinstance(imap_host, str) or not imap_host.strip() or len(imap_host) > 253:
            raise ValueError("imap_host_invalid")
        self.imap_host = imap_host.strip().lower()
        self.imap_port = imap_port
        self.timeout_seconds = timeout_seconds

    def list_folders(self, credential: Mapping[str, str]) -> tuple[MailboxFolder, ...]:
        client = self._connect(credential)
        try:
            status, data = client.list()
            if status != "OK" or not isinstance(data, (list, tuple)):
                raise ImapInventoryError("imap_list_failed")
            result: list[MailboxFolder] = []
            seen: set[str] = set()
            for raw in data:
                if not isinstance(raw, bytes):
                    continue
                folder = _parse_list_entry(raw)
                if folder is None or folder.folder_ref in seen:
                    continue
                seen.add(folder.folder_ref)
                result.append(folder)
            return tuple(result)
        except ImapInventoryError:
            raise
        except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
            raise ImapInventoryError("imap_list_failed") from exc
        finally:
            _logout(client)

    def read_headers(
        self,
        credential: Mapping[str, str],
        folder_ref: str,
        *,
        batch_size: int = 100,
    ) -> MailboxSnapshot:
        if not 1 <= batch_size <= _MAX_BATCH_SIZE:
            raise ValueError("imap_batch_size_invalid")
        mailbox = _folder_ref(folder_ref)
        client = self._connect(credential)
        try:
            initial_status = _status_counts(client, mailbox)
            uid_validity, selected_count = _select_readonly(client, mailbox, None)
            uid_next = _optional_response_integer(client, "UIDNEXT")

            search_status, search_data = client.uid("SEARCH", "", "ALL")
            if search_status != "OK":
                raise ImapInventoryError("imap_search_failed")
            expected_uids = sorted(_search_uids(search_data))
            headers_by_uid, missing, gaps = _fetch_headers(client, expected_uids, batch_size)

            status_after = _status_counts(client, mailbox)
            status_before_count = initial_status.get("MESSAGES")
            status_after_count = status_after.get("MESSAGES")
            known_counts = [selected_count, len(expected_uids), len(headers_by_uid)]
            known_counts.extend(
                count for count in (status_before_count, status_after_count) if count is not None
            )
            known_total = max(known_counts, default=0)
            if status_before_count is not None and status_before_count > selected_count:
                gaps.add("status_count_exceeds_selected")
            if status_after_count is not None and status_after_count > selected_count:
                gaps.add("status_after_count_exceeds_selected")
            if (
                status_before_count is not None
                and status_after_count is not None
                and status_before_count != status_after_count
            ):
                gaps.add("status_count_changed_during_read")
            if len(expected_uids) != selected_count:
                gaps.add("uid_search_count_mismatch")
            if missing:
                gaps.add("headers_missing")
            if known_total > len(headers_by_uid):
                gaps.add("known_total_exceeds_headers_fetched")

            return MailboxSnapshot(
                folder_ref=mailbox,
                uid_validity=uid_validity,
                uid_next=uid_next,
                initial_status_message_count=status_before_count,
                selected_exists_count=selected_count,
                uid_search_count=len(expected_uids),
                headers_fetched_count=len(headers_by_uid),
                headers=tuple(headers_by_uid[uid] for uid in sorted(headers_by_uid)),
                missing_uids=tuple(sorted(missing)),
                status_after_message_count=status_after_count,
                known_total_count=known_total,
                complete=not gaps,
                coverage_scope="provider_visible",
                gaps=tuple(sorted(gaps)),
            )
        except ImapInventoryError:
            raise
        except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
            raise ImapInventoryError("imap_inventory_failed") from exc
        finally:
            _logout(client)

    def fetch_by_uid(
        self,
        credential: Mapping[str, str],
        folder_ref: str,
        uid_validity: str,
        uid: int,
        *,
        max_bytes: int = MAX_MESSAGE_BYTES,
    ) -> bytes:
        result = self.fetch_many_by_uid(
            credential,
            folder_ref,
            uid_validity,
            (uid,),
            max_bytes=max_bytes,
        )[0]
        if result.error_code is not None or result.raw_message is None:
            raise ImapInventoryError(result.error_code or "imap_message_not_returned")
        return result.raw_message

    def fetch_many_by_uid(
        self,
        credential: Mapping[str, str],
        folder_ref: str,
        uid_validity: str,
        uids: Sequence[int],
        *,
        max_bytes: int = MAX_MESSAGE_BYTES,
    ) -> tuple[MessageBody, ...]:
        if not 1 <= max_bytes <= 64 * 1024 * 1024:
            raise ValueError("imap_message_limit_invalid")
        requested = tuple(dict.fromkeys(uids))
        if any(not isinstance(uid, int) or uid < 1 for uid in requested):
            raise ValueError("imap_uid_invalid")
        if len(requested) > 1000:
            raise ValueError("imap_uid_batch_too_large")
        mailbox = _folder_ref(folder_ref)
        client = self._connect(credential)
        try:
            _select_readonly(client, mailbox, uid_validity)
            return _fetch_bodies(client, requested, max_bytes)
        except ImapInventoryError:
            raise
        except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
            raise ImapInventoryError("imap_body_fetch_failed") from exc
        finally:
            _logout(client)

    def read_new_headers(
        self,
        credential: Mapping[str, str],
        folder_ref: str,
        *,
        validity: str | None,
        registered: set[int],
    ) -> HeaderDelta:
        """Read only unseen headers, including older mail newly made visible."""
        mailbox = _folder_ref(folder_ref)
        client = self._connect(credential)
        try:
            total = _status_counts(client, mailbox).get("MESSAGES", 0)
            current, selected = _select_readonly(client, mailbox, None)
            status, data = client.uid("SEARCH", "", "ALL")
            if status != "OK" or not data or not any(isinstance(x, bytes) for x in data):
                raise ImapInventoryError("imap_search_failed")
            visible = _search_uids(data)
            pending = visible - registered if current == validity else visible
            newest = sorted(pending)[-500:]
            headers, missing, _ = _fetch_headers(client, newest, 100)
            # Some servers only expose their global count after SELECT.
            after = _status_counts(client, mailbox).get("MESSAGES", 0)
            return HeaderDelta(
                current,
                tuple(headers[uid] for uid in sorted(headers)),
                max(total, after, selected, len(visible)),
                len(visible),
                len(pending) - len(newest),
                len(missing),
            )
        except ImapInventoryError:
            raise
        except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
            raise ImapInventoryError("imap_inventory_failed") from exc
        finally:
            _logout(client)

    def read_page(
        self,
        credential: Mapping[str, str],
        folder_ref: str = "INBOX",
        *,
        uid_validity: str | None = None,
        after_uid: int = 0,
        limit: int = 25,
        registered_uids: set[int] | None = None,
    ) -> MailboxPage:
        """Fetch only new bodies, counting all visible UIDs to expose coverage gaps."""
        if type(after_uid) is not int or after_uid < 0 or (after_uid and not uid_validity):
            raise ValueError("imap_cursor_invalid")
        if not 1 <= limit <= 100:
            raise ValueError("imap_batch_size_invalid")
        mailbox = _folder_ref(folder_ref)
        client = self._connect(credential)
        try:
            total = _status_counts(client, mailbox).get("MESSAGES", 0)
            validity, selected = _select_readonly(client, mailbox, uid_validity)
            status, data = client.uid("SEARCH", "", "ALL")
            if status != "OK":
                raise ImapInventoryError("imap_search_failed")
            if not isinstance(data, (list, tuple)) or not any(
                isinstance(row, bytes) for row in data
            ):
                raise ImapInventoryError("imap_search_failed")
            visible = _search_uids(data)
            # History can become visible after the administrator changes the
            # client date range. The high-water mark alone misses older UIDs.
            if registered_uids is None:
                pending = sorted(uid for uid in visible if uid > after_uid)
            else:
                pending = sorted(set(visible).difference(registered_uids))
            return MailboxPage(
                uid_validity=validity,
                messages=_fetch_bodies(client, pending[:limit], MAX_MESSAGE_BYTES),
                has_more=len(pending) > limit,
                known_total_count=max(total, selected, len(visible)),
                uid_search_count=len(visible),
            )
        except (imaplib.IMAP4.error, OSError) as exc:
            raise ImapInventoryError("imap_inventory_failed") from exc
        finally:
            _logout(client)

    def _connect(self, credential: Mapping[str, str]) -> imaplib.IMAP4_SSL:
        return connect_imap(self.imap_host, self.imap_port, credential, self.timeout_seconds)


def _fetch_headers(
    client: imaplib.IMAP4_SSL,
    expected_uids: list[int],
    batch_size: int,
) -> tuple[dict[int, MessageHeader], set[int], set[str]]:
    headers_by_uid: dict[int, MessageHeader] = {}
    missing = set(expected_uids)
    gaps: set[str] = set()
    for offset in range(0, len(expected_uids), batch_size):
        batch = expected_uids[offset : offset + batch_size]
        sequence_set = ",".join(str(uid) for uid in batch)
        try:
            fetch_status, fetch_data = client.uid(
                "FETCH",
                sequence_set,
                f"(UID RFC822.SIZE {_HEADER_FIELDS})",
            )
        except (imaplib.IMAP4.error, OSError, TimeoutError):
            gaps.add("header_fetch_failed")
            continue
        if fetch_status != "OK":
            gaps.add("header_fetch_failed")
            continue
        for item in fetch_data or []:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            metadata, raw_header = item
            if not isinstance(metadata, bytes) or not isinstance(raw_header, bytes):
                continue
            uid_match = re.search(rb"\bUID\s+(\d+)\b", metadata)
            if uid_match is None:
                gaps.add("header_uid_missing")
                continue
            uid = int(uid_match.group(1))
            if uid not in missing:
                gaps.add("unexpected_or_duplicate_header_uid")
                continue
            size_match = re.search(rb"\bRFC822\.SIZE\s+(\d+)\b", metadata)
            size_bytes = int(size_match.group(1)) if size_match else None
            try:
                headers_by_uid[uid] = _parse_header(uid, size_bytes, raw_header)
            except (ValueError, TypeError, LookupError):
                gaps.add("header_parse_failed")
                continue
            missing.discard(uid)

    return headers_by_uid, missing, gaps


def _select_readonly(
    client: imaplib.IMAP4_SSL, mailbox: str, uid_validity: str | None
) -> tuple[str, int]:
    status, data = client.select(mailbox, readonly=True)
    if status != "OK":
        raise ImapInventoryError("imap_select_failed")
    validity = _response_integer(client, "UIDVALIDITY")
    if not validity:
        raise ImapInventoryError("imap_uidvalidity_missing")
    if uid_validity is not None and str(validity) != str(uid_validity):
        raise ImapInventoryError("imap_uidvalidity_changed")
    return str(validity), _first_integer(data)


def _fetch_bodies(
    client: imaplib.IMAP4_SSL, requested: Sequence[int], max_bytes: int
) -> tuple[MessageBody, ...]:
    if not requested:
        return ()

    sizes: dict[int, int] = {}
    metadata_status, metadata_data = client.uid(
        "FETCH", ",".join(str(uid) for uid in requested), "(UID RFC822.SIZE)"
    )
    if metadata_status != "OK":
        raise ImapInventoryError("imap_size_fetch_failed")
    for item in metadata_data or []:
        if not isinstance(item, bytes):
            continue
        uid_match = re.search(rb"\bUID\s+(\d+)\b", item)
        size_match = re.search(rb"\bRFC822\.SIZE\s+(\d+)\b", item)
        if uid_match and size_match:
            uid = int(uid_match.group(1))
            if uid in requested:
                sizes[uid] = int(size_match.group(1))

    errors: dict[int, str] = {
        uid: "imap_message_too_large" for uid, size in sizes.items() if size > max_bytes
    }
    for uid in requested:
        if uid not in sizes:
            errors[uid] = "imap_message_not_returned"
    eligible = [uid for uid in requested if uid in sizes and uid not in errors]
    messages: dict[int, bytes] = {}
    for offset in range(0, len(eligible), 25):
        batch = eligible[offset : offset + 25]
        body_status, body_data = client.uid(
            "FETCH",
            ",".join(str(uid) for uid in batch),
            "(UID BODY.PEEK[])",
        )
        if body_status != "OK":
            for uid in batch:
                errors[uid] = "imap_body_fetch_failed"
            continue
        for item in body_data or []:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            metadata, raw_message = item
            if not isinstance(metadata, bytes) or not isinstance(raw_message, bytes):
                continue
            uid_match = re.search(rb"\bUID\s+(\d+)\b", metadata)
            if uid_match is None:
                continue
            uid = int(uid_match.group(1))
            if uid not in batch:
                continue
            literal_match = re.search(rb"\{(\d+)\}", metadata)
            if literal_match is None:
                errors[uid] = "imap_fetch_partial"
                continue
            literal_bytes = int(literal_match.group(1))
            if len(raw_message) != literal_bytes:
                errors[uid] = "imap_fetch_partial"
                continue
            if len(raw_message) > max_bytes:
                errors[uid] = "imap_message_too_large"
                continue
            messages[uid] = raw_message
    return tuple(
        MessageBody(
            uid=uid,
            raw_message=messages.get(uid),
            error_code=errors.get(uid)
            or (None if uid in messages else "imap_message_not_returned"),
        )
        for uid in requested
    )


def connect_imap(
    imap_host: str, imap_port: int, credential: Mapping[str, str], timeout_seconds: float
) -> imaplib.IMAP4_SSL:
    """Authenticate over verified TLS. The caller must log out the returned session."""
    username = _credential_value(credential, "username")
    password = credential.get("password")
    access_token = credential.get("access_token")
    if not password and not access_token:
        raise ImapInventoryError("imap_credential_missing")
    try:
        imap_host, imap_port = imap_endpoint(username, imap_host, imap_port)
    except ValueError as exc:
        raise ImapInventoryError(str(exc)) from exc
    client: imaplib.IMAP4_SSL | None = None
    try:
        client = imaplib.IMAP4_SSL(
            imap_host,
            imap_port,
            ssl_context=ssl.create_default_context(),
            timeout=timeout_seconds,
        )
        if access_token:
            auth_string = f"user={username}\x01auth=Bearer {access_token}\x01\x01"
            client.authenticate("XOAUTH2", lambda _: auth_string.encode("utf-8"))
        else:
            client.login(username, password or "")
        return client
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        if client is not None:
            _logout(client)
        raise ImapInventoryError("imap_provider_unavailable") from exc


def _parse_header(uid: int, size_bytes: int | None, raw_header: bytes) -> MessageHeader:
    message = BytesParser(policy=policy.default).parsebytes(raw_header, headersonly=True)
    subject = _decoded_header(message.get("Subject"))
    from_header = _decoded_header(message.get("From"))
    addresses = getaddresses([from_header]) if from_header else []
    from_name, from_address = next(
        ((name or None, address or None) for name, address in addresses if name or address),
        (None, None),
    )
    date_header = _decoded_header(message.get("Date")) or None
    received_at: datetime | None = None
    if date_header:
        try:
            received_at = parsedate_to_datetime(date_header)
            if received_at.tzinfo is None:
                received_at = received_at.replace(tzinfo=UTC)
            received_at = received_at.astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            received_at = None
    message_id = _decoded_header(message.get("Message-ID")) or None
    return MessageHeader(
        uid=uid,
        size_bytes=size_bytes,
        subject=subject,
        from_address=from_address,
        from_name=from_name,
        date=received_at,
        date_header=date_header,
        message_id=message_id,
        in_reply_to=(_decoded_header(message.get("In-Reply-To")) or "")[:512],
        references=tuple(re.findall(r"<[^<>\s]{1,255}>", str(message.get("References", "")))[:64]),
    )


def _decoded_header(value: object) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except (LookupError, TypeError, ValueError):
        return str(value)


def _parse_list_entry(raw: bytes) -> MailboxFolder | None:
    match = re.match(
        rb'^\(([^)]*)\)\s+(NIL|"(?:\\.|[^"\\])*")\s+(.+)$',
        raw.strip(),
    )
    if match is None:
        return None
    raw_attributes, raw_delimiter, raw_mailbox = match.groups()
    attributes = tuple(
        value.decode("ascii", "replace") for value in raw_attributes.split() if value
    )
    if raw_delimiter == b"NIL":
        delimiter = None
    else:
        delimiter = _unquote(raw_delimiter).decode("ascii", "replace")
    mailbox_wire = raw_mailbox.decode("ascii", "strict")
    mailbox_value = _unquote(raw_mailbox) if raw_mailbox.startswith(b'"') else raw_mailbox
    name = _decode_modified_utf7(mailbox_value)
    return MailboxFolder(
        name=name,
        folder_ref=mailbox_wire,
        attributes=attributes,
        delimiter=delimiter,
        selectable=not any(value.casefold() == "\\noselect" for value in attributes),
    )


def _unquote(value: bytes) -> bytes:
    if len(value) >= 2 and value.startswith(b'"') and value.endswith(b'"'):
        value = value[1:-1]
    return re.sub(rb"\\(.)", rb"\1", value)


def _decode_modified_utf7(value: bytes) -> str:
    text = value.decode("ascii", "replace")

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if not token:
            return "&"
        encoded = token.replace(",", "/")
        encoded += "=" * (-len(encoded) % 4)
        try:
            return base64.b64decode(encoded, validate=True).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            return match.group(0)

    return re.sub(r"&([^-]*)-", replace, text)


def _folder_ref(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 1000
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError("imap_folder_ref_invalid")
    quoted = re.fullmatch(r'"(?:[^"\\\x00-\x1f\x7f]|\\[^\x00-\x1f\x7f])*"', value)
    atom = re.fullmatch(r'[^\s(){}%*"\\\]\x00-\x1f\x7f]+', value)
    if quoted is None and atom is None:
        raise ValueError("imap_folder_ref_invalid")
    return value


def _credential_value(credential: Mapping[str, str], key: str) -> str:
    value = credential.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ImapInventoryError("imap_credential_missing")
    return value.strip()


def _search_uids(data: object) -> set[int]:
    result: set[int] = set()
    if isinstance(data, (list, tuple)):
        for item in data:
            if isinstance(item, bytes):
                result.update(int(value) for value in item.split() if value.isdigit())
    return result


def _first_integer(data: object) -> int:
    if isinstance(data, (list, tuple)):
        for item in data:
            if isinstance(item, bytes) and item.isdigit():
                return int(item)
    raise ImapInventoryError("imap_select_count_missing")


def _status_counts(client: imaplib.IMAP4_SSL, mailbox: str) -> dict[str, int]:
    try:
        status, data = client.status(mailbox, "(MESSAGES UIDNEXT UIDVALIDITY)")
    except (imaplib.IMAP4.error, OSError, TimeoutError):
        return {}
    if status != "OK" or not isinstance(data, (list, tuple)):
        return {}
    raw = b" ".join(item for item in data if isinstance(item, bytes))
    return {
        name.decode("ascii"): int(value)
        for name, value in re.findall(rb"\b(MESSAGES|UIDNEXT|UIDVALIDITY)\s+(\d+)\b", raw)
    }


def _response_integer(client: imaplib.IMAP4_SSL, key: str) -> int | None:
    try:
        _status, data = client.response(key)
    except (imaplib.IMAP4.error, OSError, TimeoutError):
        return None
    if isinstance(data, (list, tuple)):
        for item in data:
            if isinstance(item, bytes) and item.isdigit():
                return int(item)
    return None


def _optional_response_integer(client: imaplib.IMAP4_SSL, key: str) -> int | None:
    return _response_integer(client, key)


def _logout(client: imaplib.IMAP4_SSL) -> None:
    with suppress(imaplib.IMAP4.error, OSError, TimeoutError):
        client.logout()
