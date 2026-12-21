"""Encrypted durable compose, reply and forward outbox for the local workspace."""

from __future__ import annotations

import asyncio
import base64
import binascii
import builtins
import copy
import hashlib
import mimetypes
import re
import smtplib
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from local_host.project_tracking import SENT_NAMES
from local_host.resume_screening import (
    ScreeningError,
    ScreeningService,
    cache_key,
    open_smtp,
)
from local_host.screening_mail import raw_mail
from local_host.screening_store import mailbox_scope, valid_mailbox
from mailhub.mime import MAX_MESSAGE_BYTES

_MAX_RECIPIENTS = 10
_MAX_SUBJECT = 300
_MAX_BODY = 20_000
_MAX_FILES = 10
_MAX_FILE_BYTES = 10 * 1024 * 1024
_MAX_TOTAL_FILE_BYTES = 16 * 1024 * 1024
# Base64 expansion plus a bounded allowance for JSON and draft text.
MAX_DRAFT_REQUEST_BYTES = 4 * ((_MAX_TOTAL_FILE_BYTES + 2) // 3) + 512 * 1024
_SMTP_POLICY = policy.SMTP.clone(cte_type="7bit")
_THREAD_ID = re.compile(
    r"<[^<>@\x00-\x20\x7f-\U0010ffff]+@[^<>@\x00-\x20\x7f-\U0010ffff]+>"
)


class MailOutboxError(RuntimeError):
    """Stable, safe-to-return error code for outbox operations."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clean_address(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 320:
        raise MailOutboxError("mail_outbox_recipient_invalid")
    if any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise MailOutboxError("mail_outbox_recipient_invalid")
    parsed = getaddresses([value])
    if len(parsed) != 1 or not parsed[0][1]:
        raise MailOutboxError("mail_outbox_recipient_invalid")
    address = parsed[0][1]
    if (
        "@" not in address
        or not address.split("@", 1)[0]
        or not address.rsplit("@", 1)[1]
    ):
        raise MailOutboxError("mail_outbox_recipient_invalid")
    if any(char.isspace() for char in address):
        raise MailOutboxError("mail_outbox_recipient_invalid")
    try:
        Address(addr_spec=address)
    except (TypeError, ValueError):
        raise MailOutboxError("mail_outbox_recipient_invalid") from None
    return address


def _recipients(values: object, *, allow_empty: bool) -> list[str]:
    if not isinstance(values, list):
        raise MailOutboxError("mail_outbox_recipient_invalid")
    if len(values) > _MAX_RECIPIENTS or (not allow_empty and not values):
        raise MailOutboxError("mail_outbox_recipient_count_invalid")
    normalized = [_clean_address(value) for value in values]
    if len({item.casefold() for item in normalized}) != len(normalized):
        raise MailOutboxError("mail_outbox_recipient_duplicate")
    return normalized


def _envelope(record: dict[str, Any]) -> list[str]:
    """Enforce a single recipient limit and reject duplicates across roles."""
    return _recipients(
        [*record["to"], *record.get("cc", []), *record.get("bcc", [])],
        allow_empty=True,
    )


def _content(subject: object, body_text: object) -> tuple[str, str]:
    if not isinstance(subject, str) or len(subject) > _MAX_SUBJECT:
        raise MailOutboxError("mail_outbox_subject_invalid")
    if any(char in subject for char in "\r\n\x00"):
        raise MailOutboxError("mail_outbox_subject_invalid")
    if not isinstance(body_text, str) or len(body_text) > _MAX_BODY:
        raise MailOutboxError("mail_outbox_body_invalid")
    if "\x00" in body_text:
        raise MailOutboxError("mail_outbox_body_invalid")
    try:
        body_text.encode("utf-8")
    except UnicodeEncodeError:
        raise MailOutboxError("mail_outbox_body_invalid") from None
    return subject, body_text


def _message_id(sender: str) -> str:
    domain = sender.rsplit("@", 1)[-1].encode("idna").decode("ascii")
    return f"<mailhub-{uuid4().hex}@{domain}>"


def _attachments(record: dict[str, Any], changes: object) -> list[dict[str, Any]]:
    """Replace the ordered list, accepting references only to this revision."""
    if record["kind"] not in {"compose", "reply"} or not isinstance(changes, list):
        raise MailOutboxError("mail_outbox_attachment_invalid")
    if len(changes) > _MAX_FILES:
        raise MailOutboxError("mail_outbox_attachment_count_invalid")
    existing = {item["id"]: item for item in record.get("_attachments", [])}
    files = []
    total = 0
    for change in changes:
        if not isinstance(change, dict):
            raise MailOutboxError("mail_outbox_attachment_invalid")
        if set(change) == {"id"} and isinstance(change["id"], str):
            saved = existing.pop(change["id"], None)
            if not saved:
                raise MailOutboxError("mail_outbox_attachment_invalid")
        else:
            name, data = change.get("name"), change.get("data_base64")
            if (
                set(change) != {"name", "data_base64"}
                or not isinstance(name, str)
                or not name.strip()
                or name in {".", ".."}
                or len(name) > 255
                or re.search(
                    r"[/\\:\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]",
                    name,
                )
                or not isinstance(data, str)
            ):
                raise MailOutboxError("mail_outbox_attachment_invalid")
            if len(data) > 4 * ((_MAX_FILE_BYTES + 2) // 3):
                raise MailOutboxError("mail_outbox_attachment_too_large")
            try:
                size = len(base64.b64decode(data, validate=True))
            except (ValueError, binascii.Error):
                raise MailOutboxError("mail_outbox_attachment_invalid") from None
            if size > _MAX_FILE_BYTES:
                raise MailOutboxError("mail_outbox_attachment_too_large")
            saved = {"id": uuid4().hex, "name": name, "size": size, "_data": data}
        total += saved["size"]
        if total > _MAX_TOTAL_FILE_BYTES:
            raise MailOutboxError("mail_outbox_attachment_total_too_large")
        files.append(saved)
    return files


def _decode_wire(value: object) -> bytes:
    if not isinstance(value, str):
        raise MailOutboxError("mail_outbox_wire_not_prepared")
    try:
        wire = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise MailOutboxError("mail_outbox_wire_invalid") from None
    if not wire:
        raise MailOutboxError("mail_outbox_wire_invalid")
    return wire


def _strip_blind_copy_headers(message: Message, depth: int = 0) -> bool:
    """Sanitize the outbound MIME tree, including attached messages."""
    changed = False
    for part in message.walk():
        for header in ("Bcc", "Resent-Bcc"):
            if header in part:
                del part[header]
                changed = True
        # The parser walks ordinary message/rfc822 parts, but leaves
        # transfer-encoded messages and binary .eml files opaque.
        if part.get_content_type() in {"message/rfc822", "message/global"}:
            encoding = str(part.get("Content-Transfer-Encoding", "7bit")).lower()
            if encoding not in {"7bit", "8bit", "binary"}:
                raise MailOutboxError("mail_outbox_source_invalid")
        if part.is_multipart() or not (part.get_filename() or "").lower().endswith(
            ".eml"
        ):
            continue
        payload = part.get_payload(decode=True)
        if depth >= 10 or not isinstance(payload, bytes) or part.defects:
            raise MailOutboxError("mail_outbox_source_invalid")
        nested = BytesParser(policy=policy.default).parsebytes(payload)
        if not nested.keys():
            raise MailOutboxError("mail_outbox_source_invalid")
        if _strip_blind_copy_headers(nested, depth + 1):
            del part["Content-Transfer-Encoding"]
            part["Content-Transfer-Encoding"] = "base64"
            part.set_payload(base64.encodebytes(nested.as_bytes(policy=_SMTP_POLICY)))
            changed = True
    return changed


def _outgoing_wire(record: dict[str, Any], item: dict[str, Any]) -> bytes:
    wire = _decode_wire(item.get("_wire"))
    # Older drafts may have already cached an unsanitized forward. Check
    # both downloads and retries, without modifying historical deliveries.
    if record["kind"] == "forward" and item["status"] in {"pending", "failed"}:
        message = BytesParser(policy=policy.default).parsebytes(wire)
        if _strip_blind_copy_headers(message):
            wire = message.as_bytes(policy=_SMTP_POLICY)
            if len(wire) > MAX_MESSAGE_BYTES:
                raise MailOutboxError("mail_outbox_message_too_large")
            item["_wire"] = base64.b64encode(wire).decode("ascii")
    return wire


def _public(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "kind": record["kind"],
        "status": record["status"],
        "revision": record["revision"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "sender": record["sender"],
        "to": list(record["to"]),
        "cc": list(record.get("cc", [])),
        "bcc": list(record.get("bcc", [])),
        "attachments": [
            {"id": item["id"], "name": item["name"], "size": item["size"]}
            for item in record.get("_attachments", [])
        ],
        "requires_review": bool(
            record["kind"] != "compose"
            or record.get("_review_in_workspace")
            or record.get("workbuddy_request")
            or record.get("_to_changed")
            or record.get("cc")
            or record.get("bcc")
            or record.get("_attachments")
        ),
        **(
            {"workbuddy_request": record["workbuddy_request"]}
            if "workbuddy_request" in record
            else {}
        ),
        "has_source": len(record["items"]) == 1
        and bool(record["items"][0].get("_source_raw")),
        "subject": record["subject"],
        "body_text": record["body_text"],
        "source_job_id": record["source_job_id"],
        "source_result_ids": list(record["source_result_ids"]),
        "error_code": record["error_code"],
        "items": [
            {
                "id": item["id"],
                "subject": item["subject"],
                "status": item["status"],
                "source_result_id": item["source_result_id"],
                "message_id": item["message_id"],
                "error_code": item["error_code"],
                "sent_copy_status": item["sent_copy_status"],
            }
            for item in record["items"]
        ],
    }


_draft_request: ContextVar[dict[str, Any] | None] = ContextVar(
    "workspace_draft_request", default=None
)


def draft_request_id():
    request = _draft_request.get()
    return request["id"] if request else None


@contextmanager
def draft_request(chat, state, run_id, message, context, choice):
    """One chat draft per scoped request. Non-chat outbox callers keep random IDs."""
    account = chat.service.store.config("account")
    if not run_id or not chat.mail or not valid_mailbox(account or {}):
        yield None
        return
    scope = mailbox_scope(account)
    key = cache_key("workspace-draft", scope, state["_key"], state["thread_id"], run_id)
    boundary = chat.recall_after()
    digest = cache_key(
        message,
        context or {},
        boundary,
        choice.model_dump(exclude={"request_id"}) if choice else None,
    )
    request = dict(
        id=str(uuid5(NAMESPACE_URL, key)),
        digest=digest,
        scope=scope,
        progress=chat.progress,
        chat=chat,
        state=state,
        boundary=boundary,
        followup=bool((context or {}).get("scope")),
        previous=state["messages"][-1]["id"] if state["messages"] else None,
    )
    token = _draft_request.set(request)
    try:
        yield request
    finally:
        _draft_request.reset(token)


class MailOutbox:
    """Persist drafts and delivery outcomes without exposing wire data."""

    def __init__(self, service: ScreeningService) -> None:
        self.service = service
        self.authorize_delivery: Callable[[], Awaitable[None]] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def initialize(self) -> None:
        self.service.store.initialize()
        self._import_legacy_forwards()
        self._recover()

    def _current_account(self) -> dict[str, Any]:
        account = self.service.store.config("account")
        if not isinstance(account, dict) or not valid_mailbox(account):
            raise MailOutboxError("mailbox_not_connected")
        email_address = account.get("email_address")
        if not isinstance(email_address, str):
            raise MailOutboxError("mailbox_not_connected")
        try:
            sender = _clean_address(email_address)
        except MailOutboxError:
            raise MailOutboxError("mailbox_not_connected") from None
        if sender.casefold() != email_address.strip().casefold():
            raise MailOutboxError("mailbox_not_connected")
        return account

    @staticmethod
    def _belongs_to(record: dict[str, Any], account: dict[str, Any]) -> bool:
        return (
            record.get("account_scope") == mailbox_scope(account)
            and str(record.get("sender", "")).casefold()
            == account["email_address"].casefold()
        )

    def _account_for_record(self, record: dict[str, Any]) -> dict[str, Any] | None:
        try:
            account = self._current_account()
        except MailOutboxError:
            return None
        return account if self._belongs_to(record, account) else None

    def _owned(self, record_id: str) -> dict[str, Any]:
        record = self.service.store.outbox_get(record_id)
        if record is None:
            raise MailOutboxError("mail_outbox_record_not_found")
        if self._account_for_record(record) is None:
            raise MailOutboxError("mail_outbox_account_changed")
        return record

    def list(self) -> builtins.list[dict[str, Any]]:
        try:
            account = self._current_account()
        except MailOutboxError:
            return []
        records = []
        for record in self.service.store.outbox_iter():
            if self._belongs_to(record, account):
                records.append(_public(record))
                if len(records) == 100:
                    break
        return records

    def get(self, record_id: str) -> dict[str, Any]:
        return _public(self._owned(record_id))

    def request_draft(self):
        request = _draft_request.get()
        if not request:
            return None
        record = self.service.store.outbox_get(request["id"])
        if record is None:
            # A visible receipt proves this key already committed. A missing
            # row is a reconciliation failure, never permission to regenerate.
            state = request.get("state", {})
            if state.get("last_outbox_id") == request["id"] or any(
                item.get("outbox_id") == request["id"]
                for item in state.get("messages", [])
            ):
                raise MailOutboxError("mail_outbox_record_not_found")
            return None
        if (
            record.get("id") != request["id"]
            or not self._account_for_record(record)
            or record.get("_request_digest") != request["digest"]
        ):
            raise ScreeningError("mail_selection_changed")
        return _public(record), record.get("_review_checkpoint")

    def _insert_draft(self, record):
        request = _draft_request.get()
        if not request:
            self.service.store.outbox_insert(record)
            return _public(record)
        progress = request["progress"]
        if progress.get("cancelled"):
            raise asyncio.CancelledError
        if record["account_scope"] != request["scope"]:
            raise MailOutboxError("mail_outbox_account_changed")
        record.update(id=request["id"], _request_digest=request["digest"])
        if "state" in request:
            # Ordinary compose already persisted its user turn. Project follow-up
            # and selected originals commit both messages after the draft.
            state, chat = request["state"], request["chat"]
            if chat.recall_after() != request["boundary"]:
                raise ScreeningError("personal_changed")
            current = chat._load_state()
            saved = current["messages"][-1]["id"] if current["messages"] else None
            last = state["messages"][-1] if state["messages"] else None
            user_saved = saved != request["previous"]
            if (
                state["_key"] != current["_key"]
                or state["thread_id"] != current["thread_id"]
                or state.get("hidden_through") != current.get("hidden_through")
                or (
                    user_saved
                    and not (last and last["role"] == "user" and last["id"] == saved)
                )
            ):
                raise ScreeningError("chat_thread_changed")
            checkpoint = dict(
                previous=saved,
                stage=progress.get("draft_stage"),
                user_saved=user_saved,
                hidden_through=state.get("hidden_through"),
                frontdesk="followup" if request["followup"] else "mail",
            )
            if progress.get("selection"):
                checkpoint.update(
                    frontdesk="selected_mail",
                    steps=progress.get("steps", []),
                    report=progress.get("goal_report"),
                    selection=progress["selection"],
                )
            record["_review_checkpoint"] = checkpoint
        try:
            self.service.store.outbox_insert(record)
        except (OSError, RuntimeError, sqlite3.Error):
            prior = self.request_draft()
            if prior is None:
                raise
            return prior[0]
        # INSERT OR IGNORE may have returned the other window's committed draft.
        prior = self.request_draft()
        if prior is None:
            raise MailOutboxError("mail_outbox_record_not_found")
        return prior[0]

    async def draft(
        self,
        to: builtins.list[str],
        subject: str,
        body_text: str,
        *,
        review_in_workspace: bool = False,
    ) -> dict[str, Any]:
        account = self._current_account()
        recipients = _recipients(to, allow_empty=True)
        subject, body_text = _content(subject, body_text)
        return self._compose(
            account,
            recipients,
            subject,
            body_text,
            review_in_workspace=review_in_workspace,
        )

    async def device_draft(
        self,
        device_id: str,
        request_id: str,
        to: builtins.list[str],
        subject: str,
        body_text: str,
        request_send: bool,
    ) -> dict[str, Any]:
        """Keep the caller's authorization check and local insert in one event-loop turn."""
        if (
            not isinstance(device_id, str)
            or not device_id.strip()
            or not isinstance(request_id, str)
            or not request_id.strip()
            or not isinstance(request_send, bool)
        ):
            raise MailOutboxError("mail_outbox_request_invalid")
        account = self._current_account()
        scope = mailbox_scope(account)
        recipients = _recipients(to, allow_empty=False)
        subject, body_text = _content(subject, body_text)
        if not subject.strip():
            raise MailOutboxError("mail_outbox_subject_invalid")
        if not body_text.strip():
            raise MailOutboxError("mail_outbox_body_invalid")
        try:
            key = cache_key("workbuddy-draft", scope, device_id, request_id)
            digest = cache_key(to, subject, body_text, request_send)
        except UnicodeEncodeError:
            raise MailOutboxError("mail_outbox_request_invalid") from None
        token = _draft_request.set(
            dict(
                id=str(uuid5(NAMESPACE_URL, key)),
                digest=digest,
                scope=scope,
                progress={},
            )
        )
        try:
            prior = self.request_draft()
            if prior:
                return prior[0]
            return self._compose(
                account,
                recipients,
                subject,
                body_text,
                "request_send" if request_send else "draft",
            )
        finally:
            _draft_request.reset(token)

    def _compose(
        self,
        account: dict[str, Any],
        recipients: builtins.list[str],
        subject: str,
        body_text: str,
        workbuddy_request: str | None = None,
        review_in_workspace: bool = False,
    ) -> dict[str, Any]:
        sender = account["email_address"]
        item = self._new_item(subject, None, sender)
        record = self._new_record(
            kind="compose",
            account=account,
            to=recipients,
            subject=subject,
            body_text=body_text,
            source_job_id=None,
            source_result_ids=[],
            items=[item],
        )
        if workbuddy_request:
            record["workbuddy_request"] = workbuddy_request
        if review_in_workspace:
            record["_review_in_workspace"] = True
        self._prepare_if_complete(record, item)
        return self._insert_draft(record)

    async def from_original(
        self,
        *,
        raw: bytes,
        sender: str,
        action: str,
        to: builtins.list[str],
        body_text: str,
    ) -> dict[str, Any]:
        account = self._current_account()
        current = account["email_address"]
        if current.casefold() != sender.casefold():
            raise MailOutboxError("mail_outbox_account_changed")
        if action not in {"reply", "forward"} or not raw:
            raise MailOutboxError("mail_outbox_source_invalid")
        if len(raw) > MAX_MESSAGE_BYTES:
            raise MailOutboxError("mail_outbox_message_too_large")
        original = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        if not original.keys():
            raise MailOutboxError("mail_outbox_source_invalid")
        reply = action == "reply"
        prefix = "Re:" if reply else "Fwd:"
        subject = " ".join(str(original.get("Subject", "")).split()) or "（无主题）"
        if not subject.casefold().startswith(prefix.casefold()):
            subject = f"{prefix} {subject}"
        subject, body_text = _content(subject[:_MAX_SUBJECT], body_text)
        if not body_text.strip():
            body_text = "你好，" if reply else "你好，\n\n转发这封邮件供你查看。"
        item = self._new_item(subject, None, current)
        item["_source_raw"] = base64.b64encode(raw).decode("ascii")
        if reply:
            author = original.get("From")
            if author and any(
                address.addr_spec.casefold() == current.casefold()
                for address in author.addresses
            ):
                # A sent message is a follow-up. Never infer reply-all or Bcc.
                target = original.get("To")
                others = (
                    [
                        address.addr_spec
                        for address in target.addresses
                        if address.addr_spec.casefold() != current.casefold()
                    ]
                    if target and not target.defects
                    else []
                )
                recipients = _recipients(
                    others if len(others) == 1 else [], allow_empty=True
                )
            else:
                target = original.get("Reply-To") or author
                if not target:
                    raise MailOutboxError("mail_outbox_recipient_invalid")
                # Preserve the draft when the sender uses a malformed display
                # name or multiple mailboxes. The user must supply the address.
                recipients = []
                if not target.defects and len(target.addresses) == 1:
                    recipients = _recipients(
                        [target.addresses[0].addr_spec], allow_empty=False
                    )
            # Only copy message IDs into thread headers, never arbitrary header text.
            parent = _THREAD_ID.search(str(original.get("Message-ID", "")))
            if parent:
                references = _THREAD_ID.findall(str(original.get("References", "")))
                if not references:
                    references = _THREAD_ID.findall(
                        str(original.get("In-Reply-To", ""))
                    )
                item["_in_reply_to"] = parent.group()
                item["_references"] = " ".join([*references, parent.group()])
        else:
            recipients = _recipients(to, allow_empty=True)
        record = self._new_record(
            kind=action,
            account=account,
            to=recipients,
            subject=subject,
            body_text=body_text,
            source_job_id=None,
            source_result_ids=[],
            items=[item],
        )
        self._prepare_if_complete(record, item, None if reply else raw)
        return self._insert_draft(record)

    async def forward(
        self,
        to: builtins.list[str],
        job_id: str,
        result_ids: builtins.list[str],
        body_text: str = "",
    ) -> dict[str, Any]:
        account = self._current_account()
        sender = account["email_address"]
        recipients = _recipients(to, allow_empty=True)
        _, body_text = _content("", body_text)
        source_ids = self._source_ids(result_ids)
        existing = self._matching_forward(account, recipients, job_id, source_ids)
        if existing is not None:
            return _public(existing)

        items: builtins.list[dict[str, Any]] = []
        for result_id in source_ids:
            try:
                raw = await raw_mail(self.service, job_id, result_id)
            except ScreeningError as exc:
                raise MailOutboxError(exc.code) from None
            if not self._current_account_is(account):
                raise MailOutboxError("mail_outbox_account_changed")
            original = BytesParser(policy=policy.default).parsebytes(raw)
            original_subject = str(original.get("Subject", "简历邮件"))
            original_subject = " ".join(
                original_subject.replace("\r", " ").replace("\n", " ").split()
            )
            original_subject = original_subject[: 300 - len("转发：")]
            item_subject = "转发：" + (original_subject or "简历邮件")
            item = self._new_item(item_subject[:_MAX_SUBJECT], result_id, sender)
            item["_source_raw"] = base64.b64encode(raw).decode("ascii")
            if recipients:
                item["_wire"] = base64.b64encode(
                    self._build_wire(
                        sender, recipients, item["subject"], body_text, item, raw
                    )
                ).decode("ascii")
            items.append(item)

        record_subject = (
            items[0]["subject"] if len(items) == 1 else f"转发 {len(items)} 封邮件"
        )
        record = self._new_record(
            kind="forward",
            account=account,
            to=recipients,
            subject=record_subject,
            body_text=body_text,
            source_job_id=job_id,
            source_result_ids=source_ids,
            items=items,
        )
        self.service.store.outbox_insert(record)
        return _public(record)

    def update(
        self,
        record_id: str,
        revision: int,
        to: builtins.list[str],
        subject: str,
        body_text: str,
        *,
        cc: builtins.list[str] | None = None,
        bcc: builtins.list[str] | None = None,
        attachments: builtins.list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        record = self._owned(record_id)
        if record.get("revision") != revision:
            raise MailOutboxError("mail_outbox_revision_conflict")
        if record.get("status") not in {"draft", "failed"} or any(
            item.get("status") in {"sent", "sending", "unknown"}
            for item in record.get("items", [])
        ):
            raise MailOutboxError("mail_outbox_not_editable")
        recipients = _recipients(to, allow_empty=True)
        subject, body_text = _content(subject, body_text)
        if recipients != record["to"]:
            record["_to_changed"] = True
        record["to"] = recipients
        if cc is not None:
            record["cc"] = _recipients(cc, allow_empty=True)
        if bcc is not None:
            record["bcc"] = _recipients(bcc, allow_empty=True)
        if attachments is not None:
            record["_attachments"] = _attachments(record, attachments)
        _envelope(record)
        record["subject"] = subject
        record["body_text"] = body_text
        record["error_code"] = None
        record["status"] = "draft"
        record["revision"] += 1
        for item in record["items"]:
            item["subject"] = subject
            item["status"] = "pending"
            item["error_code"] = None
            item["_sent_copy_state"] = "not_started"
            item["_wire"] = None
            self._prepare_if_complete(record, item)
        self._touch(record)
        self.service.store.outbox_save(record)
        return _public(record)

    async def send(self, record_id: str, revision: int) -> dict[str, Any]:
        if self.authorize_delivery is not None:
            await self.authorize_delivery()
        record = self._owned(record_id)
        if record.get("revision") != revision:
            raise MailOutboxError("mail_outbox_revision_conflict")
        if record.get("status") == "sending":
            return _public(record)
        if record.get("status") == "unknown":
            return _public(record)
        if record.get("status") not in {"draft", "failed", "partial", "sent"}:
            raise MailOutboxError("mail_outbox_not_sendable")
        if record["status"] == "sent" and any(
            item.get("status") != "sent" for item in record["items"]
        ):
            raise MailOutboxError("mail_outbox_not_sendable")
        if not record.get("to"):
            raise MailOutboxError("mail_outbox_recipient_required")
        if not record.get("subject"):
            raise MailOutboxError("mail_outbox_subject_required")
        _envelope(record)
        eligible = [
            item
            for item in record["items"]
            if item.get("status") in {"pending", "failed"}
            or (
                item.get("status") == "sent"
                and item.get("sent_copy_status") in {"pending", "failed", "unknown"}
            )
        ]
        if not eligible:
            return _public(record)
        for item in eligible:
            if item["status"] != "sent" and not item.get("_wire"):
                self._prepare_if_complete(record, item)
            _outgoing_wire(record, item)
        record["status"] = "sending"
        record["error_code"] = None
        self._touch(record)
        self.service.store.outbox_save(record)
        task = asyncio.create_task(self._run_send(record["id"]))
        record_id = str(record["id"])
        self._tasks[record_id] = task

        def discard_when_done(finished: asyncio.Task[None]) -> None:
            self._drop_task(record_id, finished)

        task.add_done_callback(discard_when_done)
        return _public(record)

    def _drop_task(self, record_id: str, _task: asyncio.Task[None]) -> None:
        self._tasks.pop(record_id, None)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def raw(self, record_id: str, item_id: str) -> bytes:
        record = self._owned(record_id)
        item = next((row for row in record["items"] if row.get("id") == item_id), None)
        if item is None:
            raise MailOutboxError("mail_outbox_item_not_found")
        return _outgoing_wire(record, item)

    def source_raw(self, record_id: str) -> bytes:
        record = self._owned(record_id)
        if record["kind"] not in {"reply", "forward"} or len(record["items"]) != 1:
            raise MailOutboxError("mail_outbox_source_required")
        source = record["items"][0].get("_source_raw")
        if not source:
            raise MailOutboxError("mail_outbox_source_required")
        try:
            return _decode_wire(source)
        except MailOutboxError:
            raise MailOutboxError("mail_outbox_source_invalid") from None

    @staticmethod
    def _source_ids(result_ids: object) -> builtins.list[str]:
        if not isinstance(result_ids, list) or not result_ids:
            raise MailOutboxError("mail_outbox_source_required")
        if len(result_ids) > 100 or any(
            not isinstance(item, str) or not item or len(item) > 200
            for item in result_ids
        ):
            raise MailOutboxError("mail_outbox_source_invalid")
        if len(set(result_ids)) != len(result_ids):
            raise MailOutboxError("mail_outbox_source_duplicate")
        return list(result_ids)

    def _new_item(
        self, subject: str, source_result_id: str | None, sender: str
    ) -> dict[str, Any]:
        return {
            "id": str(uuid4()),
            "subject": subject,
            "status": "pending",
            "source_result_id": source_result_id,
            "message_id": _message_id(sender),
            "error_code": None,
            "sent_copy_status": "pending",
            "_wire": None,
            "_source_raw": None,
            "_sent_copy_state": "not_started",
            "_sent_folder": None,
        }

    def _new_record(
        self,
        *,
        kind: str,
        account: dict[str, Any],
        to: builtins.list[str],
        subject: str,
        body_text: str,
        source_job_id: str | None,
        source_result_ids: builtins.list[str],
        items: builtins.list[dict[str, Any]],
    ) -> dict[str, Any]:
        now = _now()
        return {
            "id": str(uuid4()),
            "kind": kind,
            "status": "draft",
            "revision": 1,
            "created_at": now,
            "updated_at": now,
            "sender": account["email_address"],
            "account_scope": mailbox_scope(account),
            "to": to,
            "cc": [],
            "bcc": [],
            "subject": subject,
            "body_text": body_text,
            "source_job_id": source_job_id,
            "source_result_ids": source_result_ids,
            "error_code": None,
            "items": items,
            "_legacy_import": False,
        }

    def _prepare_if_complete(
        self, record: dict[str, Any], item: dict[str, Any], raw: bytes | None = None
    ) -> None:
        if not record["to"] or not item["subject"]:
            return
        if record["kind"] == "forward" and raw is None:
            raw = _decode_wire(item.get("_source_raw"))
        wire = self._build_wire(
            record["sender"],
            record["to"],
            item["subject"],
            record["body_text"],
            item,
            raw,
            cc=record.get("cc", []),
            attachments=record.get("_attachments", []),
        )
        item["_wire"] = base64.b64encode(wire).decode("ascii")

    def _build_wire(
        self,
        sender: str,
        recipients: builtins.list[str],
        subject: str,
        body_text: str,
        item: dict[str, Any],
        raw: bytes | None,
        *,
        cc: builtins.list[str] | None = None,
        attachments: builtins.list[dict[str, Any]] | None = None,
    ) -> bytes:
        message = EmailMessage(policy=_SMTP_POLICY)
        message["From"] = sender
        message["To"] = ", ".join(recipients)
        if cc:
            message["Cc"] = ", ".join(cc)
        message["Subject"] = subject
        message["Date"] = format_datetime(datetime.now(UTC))
        message["Message-ID"] = item["message_id"]
        if item.get("_in_reply_to"):
            message["In-Reply-To"] = item["_in_reply_to"]
            message["References"] = item["_references"]
        message.set_content(
            body_text or ("你好，\n\n转发这封邮件供你查看。" if raw else "")
        )
        if raw is not None:
            original = BytesParser(policy=policy.default).parsebytes(raw)
            _strip_blind_copy_headers(original)
            original_body = copy.deepcopy(original)
            for header in list(original_body.keys()):
                name = header.casefold()
                if not name.startswith("content-") and name != "mime-version":
                    del original_body[header]
            message.make_mixed()
            message.attach(original_body)
            message.add_attachment(original, filename="原始邮件.eml")
        for attachment in attachments or []:
            mime = (
                mimetypes.guess_type(attachment["name"])[0]
                or "application/octet-stream"
            )
            if mime.startswith(("message/", "multipart/")):
                mime = "application/octet-stream"
            maintype, subtype = mime.split("/", 1)
            message.add_attachment(
                base64.b64decode(attachment["_data"], validate=True),
                maintype=maintype,
                subtype=subtype,
                filename=attachment["name"],
            )
        wire = message.as_bytes(policy=_SMTP_POLICY)
        if not wire:
            raise MailOutboxError("mail_outbox_wire_invalid")
        if len(wire) > MAX_MESSAGE_BYTES:
            raise MailOutboxError("mail_outbox_message_too_large")
        return wire

    def _matching_forward(
        self,
        account: dict[str, Any],
        recipients: builtins.list[str],
        job_id: str,
        source_ids: builtins.list[str],
    ) -> dict[str, Any] | None:
        wanted_recipients = {item.casefold() for item in recipients}
        wanted_sources = set(source_ids)
        for record in self.service.store.outbox_iter():
            if (
                record.get("kind") == "forward"
                and self._belongs_to(record, account)
                and record.get("source_job_id") == job_id
                and set(record.get("source_result_ids", [])) == wanted_sources
                and {str(item).casefold() for item in record.get("to", [])}
                == wanted_recipients
                and record.get("status")
                in {"draft", "sending", "sent", "partial", "failed", "unknown"}
            ):
                return record
        return None

    def _touch(self, record: dict[str, Any]) -> None:
        record["updated_at"] = _now()

    def _save(self, record: dict[str, Any]) -> None:
        self._touch(record)
        self.service.store.outbox_save(record)

    def _recover(self) -> None:
        for record in self.service.store.outbox_iter():
            # The parent is persisted before the worker starts and between
            # items. A crash can leave it sending without a single active item.
            changed = record.get("status") == "sending"
            if "account_scope" not in record:
                scope = self.service.store.legacy_forward_scope(record)
                if scope:
                    record["account_scope"] = scope
                    self.service.store.outbox_save(record)
            for item in record.get("items", []):
                if item.get("status") == "sending":
                    item["status"] = "unknown"
                    item["error_code"] = "smtp_data_outcome_unknown"
                    changed = True
                if item.get("_sent_copy_state") == "appending":
                    item["_sent_copy_state"] = "unknown"
                    item["sent_copy_status"] = "unknown"
                    changed = True
            if changed:
                self._refresh_status(record)
                self._save(record)

    def _import_legacy_forwards(self) -> None:
        for key, payload in self.service.store.configs_with_prefix(
            "authorized-forward:"
        ):
            if not isinstance(payload, dict):
                continue
            sender = payload.get("sender")
            recipient = payload.get("recipient")
            job_id = payload.get("job_id")
            legacy_items = payload.get("items")
            if (
                not isinstance(sender, str)
                or not isinstance(recipient, str)
                or not isinstance(job_id, str)
                or not isinstance(legacy_items, list)
            ):
                continue
            try:
                sender = _clean_address(sender)
                recipient = _clean_address(recipient)
            except MailOutboxError:
                continue
            items: builtins.list[dict[str, Any]] = []
            for legacy in legacy_items:
                if not isinstance(legacy, dict) or legacy.get("state") != "accepted":
                    continue
                result_id = legacy.get("result_id")
                message_id = legacy.get("message_id")
                subject = legacy.get("subject")
                try:
                    wire = _decode_wire(legacy.get("wire"))
                except MailOutboxError:
                    continue
                if (
                    not isinstance(result_id, str)
                    or not result_id
                    or not isinstance(message_id, str)
                    or not message_id
                    or not isinstance(subject, str)
                    or not subject
                ):
                    continue
                if len(wire) > 30 * 1024 * 1024 or len(subject) > _MAX_SUBJECT:
                    continue
                legacy_item = self._new_item(subject, result_id, sender)
                legacy_item["id"] = hashlib.sha256(
                    f"{key}\0{result_id}".encode("utf-8")
                ).hexdigest()
                legacy_item["message_id"] = message_id
                legacy_item["status"] = "sent"
                legacy_item["error_code"] = None
                legacy_item["sent_copy_status"] = self._legacy_copy_status(legacy)
                legacy_item["_sent_copy_state"] = legacy.get(
                    "sent_copy_state", "not_started"
                )
                legacy_item["_wire"] = base64.b64encode(wire).decode("ascii")
                items.append(legacy_item)
            if not items:
                continue
            prepared_at = payload.get("prepared_at")
            accepted_at = max(
                (
                    str(item.get("accepted_at"))
                    for item in legacy_items
                    if isinstance(item, dict)
                    and item.get("state") == "accepted"
                    and item.get("accepted_at")
                ),
                default=str(prepared_at or _now()),
            )
            record_id = "legacy-" + hashlib.sha256(key.encode("utf-8")).hexdigest()
            record = {
                "id": record_id,
                "kind": "forward",
                "status": "sent",
                "revision": 1,
                "created_at": str(prepared_at or accepted_at),
                "updated_at": accepted_at,
                "sender": sender,
                "to": [recipient],
                "subject": items[0]["subject"],
                "body_text": "",
                "source_job_id": job_id,
                "source_result_ids": [item["source_result_id"] for item in items],
                "error_code": None,
                "items": items,
                "_legacy_import": True,
            }
            self.service.store.outbox_insert(record)

    @staticmethod
    def _legacy_copy_status(item: dict[str, Any]) -> str:
        if (
            item.get("sent_folder_verified") is True
            or item.get("sent_copy_state") == "saved"
        ):
            return "saved"
        if item.get("sent_copy_state") == "appending":
            return "unknown"
        if item.get("sent_copy_state") == "failed":
            return "failed"
        if item.get("sent_copy_state") == "unknown":
            return "unknown"
        return "pending"

    async def _run_send(self, record_id: str) -> None:
        record = self.service.store.outbox_get(record_id)
        if record is None:
            return
        try:
            for item in record["items"]:
                if item.get("status") == "sent":
                    if item.get("sent_copy_status") not in {
                        "pending",
                        "failed",
                        "unknown",
                    }:
                        continue
                    unavailable = (
                        "unknown" if item["sent_copy_status"] == "unknown" else "failed"
                    )
                    account = self._account_for_record(record)
                    if account is None:
                        item["sent_copy_status"] = unavailable
                        self._save(record)
                        continue
                    try:
                        credential = self.service.credential(account)
                        wire = _decode_wire(item.get("_wire"))
                    except Exception:
                        item["sent_copy_status"] = unavailable
                        self._save(record)
                        continue
                    item["sent_copy_status"] = await asyncio.to_thread(
                        self._save_sent_copy, record, account, credential, item, wire
                    )
                    self._save(record)
                    continue
                if item.get("status") in {"pending", "failed"}:
                    item["status"] = "sending"
                    item["error_code"] = None
                    item["_sent_copy_state"] = "not_started"
                    self._save(record)
                    account = self._account_for_record(record)
                    if account is None:
                        item["status"] = "failed"
                        item["error_code"] = "mail_outbox_account_changed"
                        self._save(record)
                        continue
                    try:
                        credential = self.service.credential(account)
                    except Exception:
                        item["status"] = "failed"
                        item["error_code"] = "mailbox_credential_unavailable"
                        self._save(record)
                        continue
                    username = credential.get("username")
                    if (
                        not isinstance(username, str)
                        or username.casefold() != record["sender"].casefold()
                    ):
                        item["status"] = "failed"
                        item["error_code"] = "mailbox_credential_unavailable"
                        self._save(record)
                        continue
                    wire = _decode_wire(item.get("_wire"))
                    outcome, code = await asyncio.to_thread(
                        self._smtp_deliver,
                        record["sender"],
                        _envelope(record),
                        credential["password"],
                        wire,
                        account,
                    )
                    if outcome == "sent":
                        item["status"] = "sent"
                        item["error_code"] = None
                        self._save(record)
                        copy_status = await asyncio.to_thread(
                            self._save_sent_copy,
                            record,
                            account,
                            credential,
                            item,
                            wire,
                        )
                        item["sent_copy_status"] = copy_status
                        self._save(record)
                    else:
                        item["status"] = outcome
                        item["error_code"] = code
                        self._save(record)
            self._refresh_status(record)
            self._save(record)
        except asyncio.CancelledError:
            for item in record.get("items", []):
                if item.get("status") == "sending":
                    item["status"] = "unknown"
                    item["error_code"] = "smtp_data_outcome_unknown"
            self._refresh_status(record)
            self._save(record)
            raise
        except Exception:
            # Unexpected worker failures are surfaced as a stable failure code;
            # any item already in SMTP DATA remains ambiguous and is frozen.
            for item in record.get("items", []):
                if item.get("status") == "sending":
                    item["status"] = "unknown"
                    item["error_code"] = "smtp_data_outcome_unknown"
            self._refresh_status(record)
            self._save(record)

    def _smtp_deliver(
        self,
        sender: str,
        recipients: builtins.list[str],
        password: str,
        wire: bytes,
        account: dict[str, Any],
    ) -> tuple[str, str | None]:
        if len(wire) > MAX_MESSAGE_BYTES:
            return "failed", "mail_outbox_message_too_large"
        smtp: smtplib.SMTP | None = None
        data_started = False
        try:
            smtp = open_smtp(account, self.service.settings)
            if not self._current_account_is(account):
                return "failed", "mail_outbox_account_changed"
            smtp.login(sender, password)
            if not self._current_account_is(account):
                return "failed", "mail_outbox_account_changed"
            code, _ = smtp.mail(sender)
            if code // 100 != 2:
                return "failed", "smtp_sender_rejected"
            refused: builtins.list[str] = []
            for recipient in recipients:
                if not self._current_account_is(account):
                    smtp.rset()
                    return "failed", "mail_outbox_account_changed"
                code, _ = smtp.rcpt(recipient)
                if code // 100 != 2:
                    refused.append(recipient)
            if refused:
                smtp.rset()
                return "failed", "smtp_recipient_rejected"
            if not self._current_account_is(account):
                smtp.rset()
                return "failed", "mail_outbox_account_changed"
            data_started = True
            code, _ = smtp.data(wire)
            if code == 250:
                return "sent", None
            return "failed", "smtp_data_rejected"
        except ScreeningError as exc:
            return "failed", exc.code
        except smtplib.SMTPDataError:
            return "failed", "smtp_data_rejected"
        except smtplib.SMTPRecipientsRefused:
            return "failed", "smtp_recipient_rejected"
        except smtplib.SMTPAuthenticationError:
            return "failed", "smtp_authentication_failed"
        except (smtplib.SMTPException, OSError, TimeoutError):
            return (
                ("unknown", "smtp_data_outcome_unknown")
                if data_started
                else ("failed", "smtp_connection_failed")
            )
        except Exception:
            return (
                ("unknown", "smtp_data_outcome_unknown")
                if data_started
                else ("failed", "smtp_connection_failed")
            )
        finally:
            if smtp is not None:
                try:
                    smtp.quit()
                except Exception:
                    pass

    def _current_account_is(self, expected: dict[str, Any]) -> bool:
        try:
            current = self._current_account()
            return mailbox_scope(current) == mailbox_scope(expected) and all(
                current.get(key) == expected.get(key)
                for key in (
                    "smtp_host",
                    "smtp_port",
                    "custom_servers",
                    "credential_ref",
                )
            )
        except MailOutboxError:
            return False

    def _save_sent_copy(
        self,
        record: dict[str, Any],
        account: dict[str, Any],
        credential: dict[str, str],
        item: dict[str, Any],
        wire: bytes,
    ) -> str:
        folder = self._sent_folder(account)
        # A lost APPEND acknowledgement is never a reason to append again.
        # A folder that could not be identified, however, caused no write.
        verify_only = item.get("_sent_copy_state") in {"unknown", "appending"} or (
            item.get("sent_copy_status") == "unknown"
            and item.get("_sent_copy_state") != "unresolved_folder"
        )
        if not folder:
            if not verify_only:
                item["_sent_copy_state"] = "unresolved_folder"
            return "unknown"
        unavailable = "unknown" if verify_only else "failed"
        if not self._current_account_is(account):
            return unavailable
        try:
            client = self.service.reader(account)._connect(credential)
        except Exception:
            return unavailable
        try:
            if not self._current_account_is(account):
                return unavailable
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                return unavailable
            status, rows = client.uid(
                "SEARCH", "HEADER", "Message-ID", f'"{item["message_id"]}"'
            )
            if status != "OK" or not isinstance(rows, (list, tuple)) or not rows:
                return unavailable
            if self._has_search_result(rows):
                item["_sent_folder"] = folder
                item["_sent_copy_state"] = "saved"
                return "saved"
            if verify_only or any(
                not isinstance(row, bytes) or row.strip() for row in rows
            ):
                return unavailable
            if not self._current_account_is(account):
                return "failed"
            item["_sent_copy_state"] = "appending"
            item["_sent_folder"] = folder
            self._save(record)
            if not self._current_account_is(account):
                item["_sent_copy_state"] = "failed"
                return "failed"
            status, _ = client.append(folder, "(\\Seen)", None, wire)
            if status == "OK":
                item["_sent_copy_state"] = "saved"
                return "saved"
            item["_sent_copy_state"] = "failed"
            return "failed"
        except Exception:
            if verify_only or item.get("_sent_copy_state") == "appending":
                item["_sent_copy_state"] = "unknown"
                return "unknown"
            item["_sent_copy_state"] = "failed"
            return "failed"
        finally:
            try:
                client.logout()
            except Exception:
                pass

    def _sent_folder(self, account: dict[str, Any]) -> str | None:
        folders = account.get("folders", [])
        if not isinstance(folders, list):
            return None
        configured = {
            value
            for value in self.service.settings.outbound_folders
            if value.strip('"').casefold() != "inbox"
        }
        explicit: set[str] = set()
        flagged: set[str] = set()
        named: set[str] = set()
        for item in folders:
            if not isinstance(item, dict):
                continue
            folder_ref = item.get("folder_ref")
            name = item.get("name")
            if not isinstance(folder_ref, str) or not folder_ref:
                continue
            name = name if isinstance(name, str) else folder_ref.strip('"')
            if "inbox" in {name.casefold(), folder_ref.strip('"').casefold()}:
                continue
            if folder_ref in configured or name in configured:
                explicit.add(folder_ref)
            if any(
                str(attr).casefold() == "\\sent" for attr in item.get("attributes", ())
            ):
                flagged.add(folder_ref)
            if name.casefold() in SENT_NAMES or name.casefold() == "sent mail":
                named.add(folder_ref)
        candidates = explicit if configured else flagged or named
        return next(iter(candidates)) if len(candidates) == 1 else None

    @staticmethod
    def _has_search_result(rows: object) -> bool:
        if not isinstance(rows, (list, tuple)):
            return False
        return any(
            isinstance(row, bytes) and any(uid.isdigit() for uid in row.split())
            for row in rows
        )

    @staticmethod
    def _refresh_status(record: dict[str, Any]) -> None:
        states = [str(item.get("status")) for item in record.get("items", [])]
        if not states:
            record["status"] = "failed"
        elif "sending" in states:
            record["status"] = "sending"
        elif all(state == "sent" for state in states):
            record["status"] = "sent"
        elif "unknown" in states and not {"pending", "failed"}.intersection(states):
            record["status"] = "unknown"
        elif "sent" in states or "unknown" in states:
            record["status"] = "partial"
        else:
            record["status"] = "failed"
        errors = [
            item.get("error_code")
            for item in record.get("items", [])
            if item.get("error_code")
        ]
        record["error_code"] = errors[0] if errors else None
