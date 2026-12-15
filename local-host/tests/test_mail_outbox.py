"""Isolated persistence and SMTP/IMAP tests for the local mail outbox."""

from __future__ import annotations

import base64
import smtplib
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Any

import pytest

from local_host.config import HostSettings
from local_host.mail_chat import WorkspaceMailChat
from local_host.mail_outbox import MailOutbox, MailOutboxError
from local_host.resume_screening import ScreeningService
from local_host.screening_mail import _raw_cache_key
from local_host.stores import LocalStores

SENDER = "screening@example.test"


@pytest.fixture()
def settings(tmp_path: Path) -> HostSettings:
    return HostSettings(
        service_token="screening-test-service-token-0123456789",
        encryption_secret="screening-test-encryption-secret-0123456789",
        database_path=tmp_path / "screening.db",
        mailhub_api_url="http://127.0.0.1:8000",
        gmail_enabled=False,
        gmail_client_id="",
        gmail_client_secret="",
        gmail_redirect_uri="http://127.0.0.1:8090/oauth/gmail/callback",
        gmail_scopes=(),
        ai_gateway_url=None,
        ai_gateway_model="test-model",
        ai_gateway_api_key="not-used",
        smtp_host="smtp.example.test",
        smtp_port=465,
    )


def _source_message(subject: str = "候选人简历") -> bytes:
    return (
        "From: Candidate <candidate@example.test>\r\n"
        "To: hiring@example.test\r\n"
        "Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        f"Subject: {subject}\r\n"
        "Message-ID: <candidate@example.test>\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="related-boundary"\r\n'
        "\r\n"
        "--related-boundary\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "\r\n"
        '<html><body><img src="cid:logo@example.test">简历内容</body></html>\r\n'
        "--related-boundary\r\n"
        "Content-Type: image/png\r\n"
        "Content-ID: <logo@example.test>\r\n"
        "Content-Transfer-Encoding: base64\r\n"
        "Content-Disposition: inline; filename=logo.png\r\n"
        "\r\n"
        "aGVsbG8=\r\n"
        "--related-boundary\r\n"
        "Content-Type: application/pdf\r\n"
        "Content-Disposition: attachment; filename=resume.pdf\r\n"
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        "cGRmLXRlc3Q=\r\n"
        "--related-boundary--\r\n"
    ).encode("utf-8")


class FakeIMAP:
    def __init__(self, hub: FakeIMAPHub) -> None:
        self.hub = hub
        self.selected = ""

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        del readonly
        self.selected = folder
        return "OK", [b"0"]

    def uid(self, *args: Any) -> tuple[str, list[bytes]]:
        search_id = str(args[-1]).strip('"') if args else ""
        return "OK", [b"1"] if search_id in self.hub.message_ids else [b""]

    def append(
        self, folder: str, flags: str, date_time: object, wire: bytes
    ) -> tuple[str, list[bytes]]:
        del folder, flags, date_time
        self.hub.append_calls += 1
        if self.hub.fail_append:
            return "NO", [b"append rejected"]
        parsed = BytesParser(policy=policy.default).parsebytes(wire, headersonly=True)
        self.hub.message_ids.add(str(parsed.get("Message-ID", "")))
        return "OK", [b"append complete"]

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"logout"]


class FakeIMAPHub:
    def __init__(self) -> None:
        self.message_ids: set[str] = set()
        self.append_calls = 0
        self.fail_append = False

    def connect(self, _credential: dict[str, str]) -> FakeIMAP:
        return FakeIMAP(self)

    def _connect(self, credential: dict[str, str]) -> FakeIMAP:
        return self.connect(credential)


class FakeSMTP:
    def __init__(self, hub: FakeSMTPHub, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self.hub = hub
        self.outcome = hub.outcomes.pop(0) if hub.outcomes else "accept"

    def ehlo(self) -> tuple[int, bytes]:
        return 250, b"hello"

    def has_extn(self, name: str) -> bool:
        return name.casefold() == "starttls"

    def starttls(self, **kwargs: Any) -> tuple[int, bytes]:
        del kwargs
        return 220, b"tls ready"

    def login(self, username: str, password: str) -> tuple[int, bytes]:
        assert username == SENDER
        assert password == "smtp-test-password"
        return 235, b"authenticated"

    def mail(self, _sender: str) -> tuple[int, bytes]:
        return 250, b"sender accepted"

    def rcpt(self, recipient: str) -> tuple[int, bytes]:
        self.hub.recipients.append(recipient)
        if self.outcome == "rcpt_reject" or recipient == self.hub.reject:
            return 550, b"recipient rejected"
        return 250, b"recipient accepted"

    def rset(self) -> tuple[int, bytes]:
        return 250, b"reset"

    def data(self, wire: bytes) -> tuple[int, bytes]:
        self.hub.wires.append(wire)
        if self.outcome == "unknown":
            raise OSError("synthetic disconnect after DATA")
        if self.outcome == "data_reject":
            raise smtplib.SMTPDataError(550, b"message rejected")
        return 250, b"accepted"

    def quit(self) -> tuple[int, bytes]:
        return 221, b"bye"


class FakeSMTPHub:
    def __init__(self) -> None:
        self.recipients: list[str] = []
        self.reject: str | None = None
        self.outcomes: list[str] = []
        self.wires: list[bytes] = []

    def connect(self, *args: Any, **kwargs: Any) -> FakeSMTP:
        return FakeSMTP(self, *args, **kwargs)


@pytest.fixture()
def workspace(
    settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub]:
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    stores.initialize()
    credential_ref = stores.store_imap_credential(
        tenant_id="b4-tenant",
        subject_id="b4-user",
        username=SENDER,
        password="application-password-test-only",
    )
    service = ScreeningService(settings, stores)
    service.initialize()
    service.store.set_config(
        "account",
        {
            "email_address": SENDER,
            "imap_host": "imap.example.test",
            "imap_port": 993,
            "credential_ref": credential_ref,
            "folders": [
                {"name": "INBOX", "folder_ref": "INBOX"},
                {"name": "Sent", "folder_ref": "Sent"},
            ],
        },
    )
    monkeypatch.setattr(
        service,
        "credential",
        lambda _account: {"username": SENDER, "password": "smtp-test-password"},
    )
    smtp = FakeSMTPHub()
    imap = FakeIMAPHub()
    monkeypatch.setattr("smtplib.SMTP_SSL", smtp.connect)
    monkeypatch.setattr("smtplib.SMTP", smtp.connect)
    monkeypatch.setattr(service, "reader", lambda _account: imap)
    outbox = MailOutbox(service)
    outbox.initialize()
    return service, outbox, smtp, imap


def _save_job(service: ScreeningService, result_ids: list[str]) -> None:
    service.store.save_job(
        {
            "id": "job-1",
            "status": "completed",
            "created_at": "2026-11-15T12:00:00+00:00",
            "account_email": SENDER,
            "coverage": [{"folder": "INBOX", "uid_validity": "77"}],
            "results": [
                {
                    "id": result_id,
                    "source": {"folder": "INBOX", "uid": 100 + index},
                }
                for index, result_id in enumerate(result_ids)
            ],
        }
    )
    for index, result_id in enumerate(result_ids):
        service.store.cache(
            _raw_cache_key(SENDER, "INBOX", "77", 100 + index),
            {"raw_base64": base64.b64encode(_source_message()).decode("ascii")},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "recipient"),
    [
        (b"Reply-To: Reply Desk <reply@example.test>\r\n", "reply@example.test"),
        (b"", "candidate@example.test"),
    ],
)
async def test_original_reply_keeps_thread_after_edit_without_forwarding_content(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    extra: bytes,
    recipient: str,
) -> None:
    service, outbox, smtp, _ = workspace
    raw = extra + b"References: <root@example.test>\r\n" + _source_message("Re: Test")
    draft = await outbox.from_original(
        raw=raw, sender=SENDER, action="reply", to=[], body_text=""
    )
    assert draft["kind"] == "reply"
    assert draft["status"] == "draft"
    assert draft["subject"] == "Re: Test"
    assert draft["to"] == [recipient]
    assert draft["body_text"]
    reopened = MailOutbox(service)
    edited = reopened.update(
        draft["id"], draft["revision"], draft["to"], "新主题", "回复内容"
    )
    wire = reopened.raw(edited["id"], edited["items"][0]["id"])
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert parsed["To"] == recipient
    assert parsed["In-Reply-To"] == "<candidate@example.test>"
    assert parsed["References"] == "<root@example.test> <candidate@example.test>"
    assert parsed["Subject"] == "新主题"
    assert parsed.get_content().strip() == "回复内容"
    assert not parsed.is_multipart()
    assert not smtp.wires


@pytest.mark.asyncio
async def test_original_forward_can_add_recipient_later_and_keeps_attachments(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    _, outbox, smtp, _ = workspace
    draft = await outbox.from_original(
        raw=_source_message(),
        sender=SENDER,
        action="forward",
        to=[],
        body_text="请查看",
    )
    assert draft["kind"] == "forward"
    assert draft["subject"] == "Fwd: 候选人简历"
    assert draft["body_text"] == "请查看"
    assert draft["to"] == []
    with pytest.raises(MailOutboxError, match="mail_outbox_recipient_required"):
        await outbox.send(draft["id"], draft["revision"])
    edited = outbox.update(
        draft["id"], draft["revision"], ["to@example.test"], "转发主题", "更新正文"
    )
    wire = outbox.raw(edited["id"], edited["items"][0]["id"])
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert parsed["To"] == "to@example.test"
    assert parsed["In-Reply-To"] is None
    original = next(p for p in parsed.walk() if p.get_filename() == "原始邮件.eml")
    assert original.get_content()["Message-ID"] == "<candidate@example.test>"
    pdf = next(p for p in original.walk() if p.get_filename() == "resume.pdf")
    assert pdf.get_payload(decode=True) == b"pdf-test"
    assert not smtp.wires


@pytest.mark.asyncio
@pytest.mark.parametrize("screening", [False, True])
async def test_forward_scrubs_blind_copies_from_all_outgoing_mime_but_keeps_source(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    screening: bool,
) -> None:
    service, outbox, smtp, _ = workspace
    inner = (
        b"Bcc: hidden1@example.test\r\n"
        b"bcc: hidden2@example.test\r\n"
        b"Resent-Bcc: hidden3@example.test\r\n" + _source_message()
    )
    source = EmailMessage()
    source["Subject"] = "Outer"
    source["Bcc"] = "hidden4@example.test"
    source["Resent-Bcc"] = "hidden5@example.test"
    source["Cc"] = "visible@example.test"
    source.set_content("Outer message")
    source.add_attachment(
        BytesParser(policy=policy.default).parsebytes(inner), filename="nested.eml"
    )
    source.add_attachment(
        inner, maintype="application", subtype="octet-stream", filename="binary.EML"
    )
    raw = source.as_bytes(policy=policy.SMTP)
    if screening:
        _save_job(service, ["one"])
        service.store.cache(
            _raw_cache_key(SENDER, "INBOX", "77", 100),
            {"raw_base64": base64.b64encode(raw).decode("ascii")},
        )
        draft = await outbox.forward(["to@example.test"], "job-1", ["one"])
    else:
        draft = await outbox.from_original(
            raw=raw,
            sender=SENDER,
            action="forward",
            to=["to@example.test"],
            body_text="",
        )
    item_id = draft["items"][0]["id"]
    wire = outbox.raw(draft["id"], item_id)
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert b"hidden" not in wire
    assert all("Bcc" not in part and "Resent-Bcc" not in part for part in parsed.walk())
    original = next(p for p in parsed.walk() if p.get_filename() == "原始邮件.eml")
    assert original.get_content()["Cc"] == "visible@example.test"
    nested = [p for p in parsed.walk() if p.get_filename() == "nested.eml"]
    assert len(nested) == 2
    assert all(
        p.get_content()["Message-ID"] == "<candidate@example.test>" for p in nested
    )
    binaries = [p for p in parsed.walk() if p.get_filename() == "binary.EML"]
    assert len(binaries) == 2
    for part in binaries:
        binary = part.get_payload(decode=True)
        assert b"hidden" not in binary
        assert b"candidate@example.test" in binary
    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    assert smtp.wires == [wire]
    saved = service.store.outbox_get(draft["id"])
    assert saved is not None
    assert base64.b64decode(saved["items"][0]["_source_raw"]) == raw


@pytest.mark.asyncio
async def test_forward_refuses_opaque_encoded_message_headers(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    _, outbox, smtp, _ = workspace
    source = (
        b"Subject: Outer\r\nContent-Type: message/rfc822\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(b"Bcc: hidden@example.test\r\n" + _source_message())
    )
    with pytest.raises(MailOutboxError, match="mail_outbox_source_invalid"):
        await outbox.from_original(
            raw=source,
            sender=SENDER,
            action="forward",
            to=["to@example.test"],
            body_text="",
        )
    assert not outbox.list()
    assert not smtp.wires


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "failed"])
async def test_legacy_cached_forward_is_sanitized_on_preview_and_delivery(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    status: str,
) -> None:
    service, outbox, smtp, _ = workspace
    draft = await outbox.from_original(
        raw=_source_message(),
        sender=SENDER,
        action="forward",
        to=["to@example.test"],
        body_text="",
    )
    old = service.store.outbox_get(draft["id"])
    assert old is not None
    item = old["items"][0]
    old_wire = base64.b64decode(item["_wire"]).replace(
        b"From: Candidate", b"Resent-Bcc: hidden@example.test\r\nFrom: Candidate"
    )
    assert b"hidden@example.test" in old_wire
    item["_wire"] = base64.b64encode(old_wire).decode("ascii")
    item["status"] = status
    if status == "failed":
        old["status"] = "failed"
    service.store.outbox_save(old)

    preview = outbox.raw(draft["id"], item["id"])
    assert b"hidden@example.test" not in preview
    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    assert smtp.wires == [preview]
    assert outbox.raw(draft["id"], item["id"]) == preview


@pytest.mark.asyncio
async def test_original_requires_current_account_and_valid_reply_address(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    _, outbox, smtp, _ = workspace
    with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
        await outbox.from_original(
            raw=_source_message(),
            sender="other@example.test",
            action="forward",
            to=[],
            body_text="",
        )
    with pytest.raises(MailOutboxError, match="mail_outbox_recipient_invalid"):
        await outbox.from_original(
            raw=b"Subject: test\r\n\r\n",
            sender=SENDER,
            action="reply",
            to=[],
            body_text="",
        )
    assert not outbox.list()
    assert not smtp.wires


@pytest.mark.asyncio
async def test_compose_draft_wire_send_and_sent_copy_are_persisted(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    _service, outbox, smtp, imap = workspace
    draft = await outbox.draft(["to@example.test"], "测试主题", "你好，正文")
    assert draft["status"] == "draft"
    assert set(draft) == {
        "id",
        "kind",
        "status",
        "revision",
        "created_at",
        "updated_at",
        "sender",
        "to",
        "cc",
        "bcc",
        "has_source",
        "requires_review",
        "subject",
        "body_text",
        "source_job_id",
        "source_result_ids",
        "error_code",
        "items",
    }
    assert set(draft["items"][0]) == {
        "id",
        "subject",
        "status",
        "source_result_id",
        "message_id",
        "error_code",
        "sent_copy_status",
    }
    wire = outbox.raw(draft["id"], draft["items"][0]["id"])
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert parsed["To"] == "to@example.test"
    assert parsed.get_content().replace("\r\n", "\n") == "你好，正文\n"
    assert "password" not in repr(draft).casefold()

    queued = await outbox.send(draft["id"], draft["revision"])
    assert queued["status"] == "sending"
    await outbox.close()
    sent = outbox.get(draft["id"])
    assert sent["status"] == "sent"
    assert sent["items"][0]["sent_copy_status"] == "saved"
    assert len(smtp.wires) == 1
    assert imap.append_calls == 1


@pytest.mark.parametrize("kind", ["compose", "reply", "forward"])
@pytest.mark.asyncio
async def test_copy_recipients_delivered_but_blind_copies_never_in_mime(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    kind: str,
) -> None:
    service, outbox, smtp, _ = workspace
    raw = b"Bcc: private@example.test\r\n" + _source_message()
    if kind == "compose":
        draft = await outbox.draft([], "主题", "正文")
    else:
        draft = await outbox.from_original(
            raw=raw, sender=SENDER, action=kind, to=[], body_text="正文"
        )
    record_id = draft["id"]
    to = ["to@example.test"]
    cc = ["copy@example.test"]
    bcc = ["blind@example.test"]
    draft = outbox.update(record_id, 1, to, "主题", "正文", cc=cc, bcc=bcc)
    # A later chat edit or older client must preserve both fields.
    reopened = MailOutbox(service)
    draft = reopened.update(record_id, 2, to, "新主题", "新正文")
    assert draft["cc"] == cc and draft["bcc"] == bcc
    assert draft["has_source"] == (kind != "compose")
    if kind != "compose":
        assert reopened.source_raw(record_id) == raw
    else:
        with pytest.raises(MailOutboxError, match="source_required"):
            reopened.source_raw(record_id)
    await reopened.send(record_id, draft["revision"])
    await reopened.close()
    assert smtp.recipients == to + cc + bcc
    (wire,) = smtp.wires
    assert wire == reopened.raw(record_id, draft["items"][0]["id"])
    assert b"blind@example.test" not in wire and b"private@example.test" not in wire
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert parsed["To"] == to[0]
    assert parsed["Cc"] == cc[0]
    assert all("Bcc" not in part for part in parsed.walk())
    assert parsed.is_multipart() == (kind == "forward")
    service.store.set_config("account", {"email_address": "other@example.test"})
    with pytest.raises(MailOutboxError, match="account_changed"):
        reopened.source_raw(record_id)


@pytest.mark.asyncio
async def test_copy_validation_legacy_drafts_clear_and_smtp_rejection(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, smtp, _ = workspace
    to = ["to@example.test"]
    record_id = (await outbox.draft(to, "标题", "正文"))["id"]
    old = service.store.outbox_get(record_id)
    assert old is not None
    del old["cc"], old["bcc"]
    service.store.outbox_save(old)
    assert outbox.get(record_id)["bcc"] == outbox.get(record_id)["cc"] == []
    for cc, bcc, error in [
        ([], ["TO@example.test"], "recipient_duplicate"),
        (["c@example.test"], ["C@example.test"], "recipient_duplicate"),
        (["bad\r\nCc: injected@example.test"], [], "recipient_invalid"),
        ([], [f"{i}@example.test" for i in range(10)], "recipient_count_invalid"),
    ]:
        with pytest.raises(MailOutboxError, match=error):
            outbox.update(record_id, 1, to, "标题", "正文", cc=cc, bcc=bcc)
    smtp.reject = "blind@example.test"
    outbox.update(
        record_id, 1, to, "标题", "正文", cc=["c@example.test"], bcc=[smtp.reject]
    )
    await outbox.send(record_id, 2)
    await outbox.close()
    assert not smtp.wires
    assert outbox.get(record_id)["status"] == "failed"
    cleared = outbox.update(record_id, 2, to, "标题", "正文", cc=[], bcc=[])
    assert cleared["cc"] == cleared["bcc"] == []
    assert b"Cc:" not in outbox.raw(record_id, cleared["items"][0]["id"])


@pytest.mark.parametrize(
    ("to", "expected"),
    [
        (SENDER, []),
        (f"{SENDER}, next@example.test", ["next@example.test"]),
        ("one@example.test, two@example.test", []),
    ],
)
@pytest.mark.asyncio
async def test_reply_to_own_message_never_defaults_to_self_or_reply_all(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    to: str,
    expected: list[str],
) -> None:
    _, outbox, _, _ = workspace
    raw = (
        f"From: {SENDER.upper()}\r\nReply-To: {SENDER}\r\nTo: {to}\r\n\r\ntext".encode()
    )
    draft = await outbox.from_original(
        raw=raw, sender=SENDER, action="reply", to=[], body_text="跟进"
    )
    assert draft["to"] == expected


@pytest.mark.asyncio
async def test_forward_preserves_original_mime_and_duplicate_send_is_idempotent(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, smtp, _imap = workspace
    _save_job(service, ["result-1"])
    draft = await outbox.forward(["to@example.test"], "job-1", ["result-1"], "请查看")
    wire = outbox.raw(draft["id"], draft["items"][0]["id"])
    parsed = BytesParser(policy=policy.default).parsebytes(wire)
    assert parsed.get_content_type() == "multipart/mixed"
    assert any(part.get_content_type() == "text/html" for part in parsed.walk())
    assert any(
        part.get("Content-ID") == "<logo@example.test>" for part in parsed.walk()
    )
    assert any(part.get_filename() == "resume.pdf" for part in parsed.walk())
    assert any(part.get_filename() == "原始邮件.eml" for part in parsed.walk())

    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    duplicate = await outbox.forward(
        ["to@example.test"], "job-1", ["result-1"], "请查看"
    )
    assert duplicate["id"] == draft["id"]
    assert duplicate["status"] == "sent"
    assert len(smtp.wires) == 1
    assert len(outbox.list()) == 1


@pytest.mark.asyncio
async def test_repeated_forward_request_reuses_sending_and_unknown_operation(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, smtp, _imap = workspace
    _save_job(service, ["result-1"])
    smtp.outcomes = ["unknown"]
    draft = await outbox.forward(["to@example.test"], "job-1", ["result-1"])
    await outbox.send(draft["id"], draft["revision"])
    in_progress = await outbox.forward(["to@example.test"], "job-1", ["result-1"])
    assert in_progress["id"] == draft["id"]
    await outbox.close()
    unresolved = await outbox.forward(["to@example.test"], "job-1", ["result-1"])
    assert unresolved["id"] == draft["id"]
    assert unresolved["status"] == "unknown"
    await outbox.send(unresolved["id"], unresolved["revision"])
    await outbox.close()
    assert len(smtp.wires) == 1
    assert len(outbox.list()) == 1


@pytest.mark.asyncio
async def test_validation_revision_and_account_isolation(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, _smtp, _imap = workspace
    with pytest.raises(MailOutboxError, match="mail_outbox_recipient_count_invalid"):
        await outbox.draft([f"u{i}@example.test" for i in range(11)], "s", "b")
    with pytest.raises(MailOutboxError, match="mail_outbox_recipient_invalid"):
        await outbox.draft(["a@example.test\r\nBcc: bad@example.test"], "s", "b")
    with pytest.raises(MailOutboxError, match="mail_outbox_subject_invalid"):
        await outbox.draft([], "s" * 301, "b")
    with pytest.raises(MailOutboxError, match="mail_outbox_body_invalid"):
        await outbox.draft([], "s", "b" * 20_001)

    draft = await outbox.draft([], "", "")
    with pytest.raises(MailOutboxError, match="mail_outbox_recipient_required"):
        await outbox.send(draft["id"], draft["revision"])
    with pytest.raises(MailOutboxError, match="mail_outbox_revision_conflict"):
        outbox.update(draft["id"], 0, ["to@example.test"], "主题", "正文")
    updated = outbox.update(draft["id"], 1, ["to@example.test"], "主题", "正文")
    assert updated["revision"] == 2
    assert updated["requires_review"]
    blocked = await WorkspaceMailChat(service, outbox).handle(
        "发送草稿", [], last_outbox_id=draft["id"]
    )
    assert blocked and "右侧核对" in blocked["reply"]
    assert outbox.get(draft["id"])["status"] == "draft"
    service.store.set_config(
        "account", {"email_address": "other@example.test", "folders": []}
    )
    assert outbox.list() == []
    with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
        outbox.get(draft["id"])


@pytest.mark.asyncio
async def test_smtp_data_unknown_is_frozen_and_explicit_rejection_is_failed(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    _service, outbox, smtp, _imap = workspace
    smtp.outcomes = ["unknown"]
    draft = await outbox.draft(["to@example.test"], "主题", "正文")
    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    unknown = outbox.get(draft["id"])
    assert unknown["status"] == "unknown"
    assert unknown["items"][0]["error_code"] == "smtp_data_outcome_unknown"
    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    assert len(smtp.wires) == 1

    smtp.outcomes = ["data_reject"]
    rejected = await outbox.draft(["to@example.test"], "主题", "正文")
    await outbox.send(rejected["id"], rejected["revision"])
    await outbox.close()
    assert outbox.get(rejected["id"])["status"] == "failed"


@pytest.mark.asyncio
async def test_partial_retry_skips_sent_items_and_sent_copy_failure_is_separate(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, smtp, imap = workspace
    _save_job(service, ["result-1", "result-2"])
    smtp.outcomes = ["accept", "rcpt_reject", "accept"]
    draft = await outbox.forward(
        ["to@example.test"], "job-1", ["result-1", "result-2"], "请查看"
    )
    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    partial = outbox.get(draft["id"])
    assert partial["status"] == "partial"
    first_message_id = partial["items"][0]["message_id"]
    assert partial["items"][0]["status"] == "sent"
    assert partial["items"][1]["status"] == "failed"

    await outbox.send(draft["id"], draft["revision"])
    await outbox.close()
    sent = outbox.get(draft["id"])
    assert sent["status"] == "sent"
    assert sent["items"][0]["status"] == "sent"
    sent_message_ids = [
        str(
            BytesParser(policy=policy.default).parsebytes(wire, headersonly=True)[
                "Message-ID"
            ]
        )
        for wire in smtp.wires
    ]
    assert sent_message_ids.count(first_message_id) == 1
    assert len(smtp.wires) == 2

    imap.fail_append = True
    failed_copy_draft = await outbox.draft(["to@example.test"], "主题", "正文")
    await outbox.send(failed_copy_draft["id"], failed_copy_draft["revision"])
    await outbox.close()
    failed_copy = outbox.get(failed_copy_draft["id"])
    assert failed_copy["status"] == "sent"
    assert failed_copy["items"][0]["status"] == "sent"
    assert failed_copy["items"][0]["sent_copy_status"] == "failed"
    data_count = len(smtp.wires)
    await outbox.send(failed_copy_draft["id"], failed_copy_draft["revision"])
    await outbox.close()
    assert len(smtp.wires) == data_count
    assert imap.append_calls >= 3


@pytest.mark.asyncio
async def test_recovery_marks_sending_unknown_and_imports_accepted_legacy_once(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, _smtp, _imap = workspace
    draft = await outbox.draft(["to@example.test"], "主题", "正文")
    record = service.store.outbox_get(draft["id"])
    assert record is not None
    record["status"] = "sending"
    record["items"][0]["status"] = "sending"
    service.store.outbox_save(record)

    old_wire = outbox.raw(draft["id"], draft["items"][0]["id"])
    service.store.set_config(
        "authorized-forward:job-legacy:to@example.test",
        {
            "job_id": "job-legacy",
            "sender": SENDER,
            "recipient": "to@example.test",
            "prepared_at": "2026-11-15T12:00:00+00:00",
            "items": [
                {
                    "result_id": "result-legacy",
                    "message_id": "<legacy@example.test>",
                    "subject": "历史转发",
                    "wire": base64.b64encode(old_wire).decode("ascii"),
                    "bytes": len(old_wire),
                    "state": "accepted",
                    "accepted_at": "2026-11-15T12:01:00+00:00",
                    "sent_folder_verified": True,
                },
                {
                    "result_id": "not-sent",
                    "message_id": "<prepared@example.test>",
                    "subject": "未发送",
                    "wire": base64.b64encode(old_wire).decode("ascii"),
                    "state": "prepared",
                },
            ],
        },
    )
    restored = MailOutbox(service)
    restored.initialize()
    recovered = restored.get(draft["id"])
    assert recovered["status"] == "unknown"
    imported = [
        item for item in restored.list() if item["source_job_id"] == "job-legacy"
    ]
    assert len(imported) == 1
    assert imported[0]["status"] == "sent"
    assert imported[0]["source_result_ids"] == ["result-legacy"]
    assert imported[0]["items"][0]["sent_copy_status"] == "saved"
    assert len(restored.list()) == 2
    restored.initialize()
    assert len(restored.list()) == 2
    await restored.close()
