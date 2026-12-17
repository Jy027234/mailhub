"""Isolated persistence and SMTP/IMAP tests for the local mail outbox."""

from __future__ import annotations

import base64
import smtplib
import time
from dataclasses import replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import httpx

from local_host.config import HostSettings
from local_host.mail_chat import WorkspaceMailChat
from local_host.mail_outbox import MailOutbox, MailOutboxError
from local_host.resume_screening import ScreeningError, ScreeningService
from local_host.screening_mail import _raw_cache_key
from local_host.screening_store import cache_identity, mailbox_scope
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
        del flags, date_time
        self.hub.append_folders.append(folder)
        self.hub.append_wires.append(wire)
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
        self.append_folders: list[str] = []
        self.append_wires: list[bytes] = []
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


@pytest.mark.parametrize("request_send", [False, True])
async def test_device_draft_replays_without_overwriting_edits_or_sending(
    workspace, request_send
):
    service, outbox, smtp, _ = workspace
    args = dict(
        device_id="device-a",
        request_id="request-1",
        to=["to@example.test"],
        subject="待核对",
        body_text="测试正文",
        request_send=request_send,
    )
    draft = await outbox.device_draft(**args)
    assert draft["status"] == "draft" and draft["requires_review"]
    assert draft["workbuddy_request"] == ("request_send" if request_send else "draft")
    assert "device_id" not in draft and "request_id" not in draft
    edited = outbox.update(draft["id"], 1, draft["to"], "人工修改", "保留")
    reopened = MailOutbox(service)
    reopened.initialize()
    assert await reopened.device_draft(**args) == edited
    for change in (
        {"request_send": not request_send},
        {"to": ["other@example.test"]},
        {"subject": "改口"},
        {"body_text": "改口"},
    ):
        with pytest.raises(ScreeningError, match="mail_selection_changed"):
            await reopened.device_draft(**(args | change))
    assert reopened.list() == [edited]
    other = await reopened.device_draft(**(args | {"device_id": "device-b"}))
    account = service.store.config("account")
    service.store.set_config("account", account | {"email_address": "b@example.test"})
    switched = await reopened.device_draft(**args)
    assert len({draft["id"], other["id"], switched["id"]}) == 3
    assert reopened.list() == [switched]
    assert not smtp.recipients and not smtp.wires


async def test_device_draft_rejects_incomplete_mail_and_leaves_compose_unchanged(
    workspace,
):
    _, outbox, _, _ = workspace
    for to, subject, body in [
        ([], "主题", "正文"),
        ([SENDER], " ", "正文"),
        ([SENDER], "主题", ""),
    ]:
        with pytest.raises(MailOutboxError):
            await outbox.device_draft("device-a", "request-1", to, subject, body, True)
    assert not outbox.list()
    regular = await outbox.draft([], "", "")
    assert not regular["requires_review"] and "workbuddy_request" not in regular


def _save_job(service: ScreeningService, result_ids: list[str]) -> None:
    account = service.store.config("account")
    assert account is not None
    service.store.save_job(
        {
            "id": "job-1",
            "status": "completed",
            "created_at": "2026-11-15T12:00:00+00:00",
            "account_email": SENDER,
            "account_scope": mailbox_scope(account),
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
            _raw_cache_key(cache_identity(account), "INBOX", "77", 100 + index),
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
async def test_draft_upload_route_bounds_streams_and_never_returns_file_payload(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_host.app import create_host_app
    from local_host.broker import build_broker
    from local_host.screening_routes import sign_token

    service, outbox, smtp, _ = workspace
    settings = service.settings
    app = create_host_app(
        settings, service.credentials, build_broker(settings, settings.database_path)
    )
    draft = await outbox.draft([], "subject", "body")
    origin = "http://127.0.0.1:8090"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=origin,
        headers={"Origin": origin},
    ) as client:
        monkeypatch.setattr("local_host.app.MAX_DRAFT_REQUEST_BYTES", 256)
        for prefix in ("/api/workspace", "/api/resume-screening"):
            token = sign_token(settings.service_token, "launch", int(time.time()) + 60)
            response = await client.post(prefix + "/session", json={"token": token})
            assert response.is_success
            url = prefix + "/outbox/" + draft["id"]

            async def stream():
                yield b" " * 200
                yield b" " * 100
                pytest.fail("Oversized streams must stop before the next chunk")

            response = await client.patch(
                url, content=stream(), headers={"Content-Type": "application/json"}
            )
            assert response.status_code == 413
            assert response.json() == {"code": "mail_outbox_attachment_total_too_large"}
            assert outbox.get(draft["id"]) == draft
        response = await client.patch(
            url,
            json={
                "revision": 1,
                "to": [],
                "subject": "title",
                "body_text": "body",
                "attachments": [{"name": "hello.txt", "data_base64": "YWJj"}],
            },
        )
        assert response.is_success, response.text
        assert (
            "YWJj" not in response.text
            and response.json()["attachments"][0]["size"] == 3
        )
        assert not smtp.wires


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["compose", "reply"])
async def test_local_files_are_encrypted_revision_bound_and_sent_only_after_review(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    kind: str,
) -> None:
    service, outbox, smtp, imap = workspace
    to = ["team@example.test"]
    if kind == "compose":
        draft = await outbox.draft([], "", "body")
    else:
        draft = await outbox.from_original(
            sender=SENDER,
            action="reply",
            raw=_source_message(),
            to=[],
            body_text="body",
        )
    data = base64.b64encode(b"confidential-test-bytes").decode("ascii")
    files = [
        {"name": "合同.pdf", "data_base64": data},
        {"name": "remove.txt", "data_base64": "YWJj"},
    ]
    saved = outbox.update(draft["id"], 1, [], "", "body", attachments=files)
    assert saved["requires_review"] and len(saved["attachments"]) == 2
    assert data not in repr(saved) and "data_base64" not in repr(outbox.list())
    account = service.store.config("account")
    assert account
    assert "合同.pdf" not in repr(WorkspaceMailChat._safe_draft_for_model(saved))
    with service.store.connect() as db:
        payload = db.execute("SELECT payload FROM screening_mail_outbox").fetchone()[0]
        assert data.encode("ascii") not in payload
    restored = MailOutbox(service)
    restored.initialize()
    assert restored.get(draft["id"]) == saved
    kept = saved["attachments"][0]
    assert kept["name"] == "合同.pdf" and kept["size"] == len(
        b"confidential-test-bytes"
    )
    other = await restored.draft(to, "other", "")
    with pytest.raises(MailOutboxError, match="attachment_invalid"):
        restored.update(
            other["id"], 1, to, "test", "", attachments=[{"id": kept["id"]}]
        )
    with pytest.raises(MailOutboxError, match="revision_conflict"):
        restored.update(draft["id"], 1, to, "test", "", attachments=[])
    restored.update(
        draft["id"], 2, to, "title", "body", attachments=[{"id": kept["id"]}]
    )
    edited = restored.update(draft["id"], 3, to, "title", "edited")
    assert edited["attachments"] == [kept]
    assert not smtp.wires and not imap.append_calls
    imap.fail_append = True
    await restored.send(draft["id"], 4)
    await restored.close()
    assert len(smtp.wires) == 1 and imap.append_wires == smtp.wires
    imap.fail_append = False
    await restored.send(draft["id"], 4)
    await restored.close()
    assert len(smtp.wires) == 1 and imap.append_wires == smtp.wires * 2
    assert restored.get(draft["id"])["items"][0]["sent_copy_status"] == "saved"
    message = BytesParser(policy=policy.default).parsebytes(smtp.wires[0])
    (attached,) = list(message.iter_attachments())
    assert attached.get_filename() == "合同.pdf"
    assert attached.get_payload(decode=True) == b"confidential-test-bytes"
    assert "resume.pdf" not in str(message)


@pytest.mark.asyncio
async def test_bad_attachment_patch_never_changes_saved_file_or_draft_revision(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outbox, smtp, _ = workspace
    monkeypatch.setattr("local_host.mail_outbox._MAX_FILE_BYTES", 3)
    monkeypatch.setattr("local_host.mail_outbox._MAX_TOTAL_FILE_BYTES", 5)
    to = ["team@example.test"]
    draft = await outbox.draft(to, "subject", "body")
    valid = {"name": "one.txt", "data_base64": "YWJj"}
    saved = outbox.update(draft["id"], 1, to, "subject", "body", attachments=[valid])
    keep = {"id": saved["attachments"][0]["id"]}
    for additions, code in (
        ([dict(valid, name="../secret")], "invalid"),
        ([dict(valid, name="file\r\nBcc: other@example.test")], "invalid"),
        ([dict(valid, data_base64="!")], "invalid"),
        ([dict(valid, data_base64="YWJjZA==")], "too_large"),
        ([keep, valid], "total_too_large"),
        ([valid] * 11, "count_invalid"),
        ([keep, keep], "invalid"),
    ):
        with pytest.raises(MailOutboxError, match="mail_outbox_attachment_" + code):
            outbox.update(draft["id"], 2, to, "unsafe", "unsafe", attachments=additions)
        assert outbox.get(draft["id"]) == saved
    cleared = outbox.update(draft["id"], 2, to, "subject", "body", attachments=[])
    assert cleared["attachments"] == [] and not cleared["requires_review"]
    original = await outbox.from_original(
        sender=SENDER, action="forward", raw=_source_message(), to=to, body_text="body"
    )
    with pytest.raises(MailOutboxError, match="mail_outbox_attachment_invalid"):
        outbox.update(original["id"], 1, to, "subject", "body", attachments=[valid])
    assert outbox.source_raw(original["id"]) == _source_message()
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
        "attachments",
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
@pytest.mark.parametrize(
    "change", [{"imap_host": "other.example.test"}, {"imap_port": 1993}]
)
async def test_same_sender_other_endpoint_cannot_read_edit_deduplicate_or_send(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    change: dict[str, Any],
) -> None:
    service, outbox, smtp, imap = workspace
    store = service.store
    original = store.config("account")
    assert original is not None
    _save_job(service, ["result"])
    to = ["team@example.test"]
    compose = await outbox.draft(to, "private", "first")
    reply = await outbox.from_original(
        sender=SENDER, action="reply", raw=_source_message(), to=[], body_text="reply"
    )
    forward = await outbox.forward(to, "job-1", ["result"])
    other = {**original, **change}
    other["cache_scope"] = mailbox_scope(other)
    store.set_config("account", other)
    assert not outbox.list()
    for record in (compose, reply, forward):
        record_id = record["id"]
        with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
            outbox.get(record_id)
        with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
            outbox.update(record_id, 1, to, "changed", "changed")
        with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
            outbox.raw(record_id, record["items"][0]["id"])
        with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
            outbox.source_raw(record_id)
        with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
            await outbox.send(record_id, 1)
    with pytest.raises(MailOutboxError, match="screening_job_not_found"):
        await outbox.forward(to, "job-1", ["result"])
    _save_job(service, ["result"])
    second = await outbox.forward(to, "job-1", ["result"])
    assert second["id"] != forward["id"]
    assert outbox.list() == [second]
    assert not smtp.wires and not imap.append_calls
    store.set_config(
        "account",
        {**original, "credential_ref": "rotated", "imap_host": "IMAP.example.test"},
    )
    assert outbox.get(compose["id"]) == compose
    assert outbox.source_raw(reply["id"]) == _source_message()
    assert outbox.get(forward["id"]) == forward


@pytest.mark.asyncio
async def test_forward_aborts_if_source_lookup_changes_the_endpoint(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, outbox, smtp, _ = workspace
    account = service.store.config("account")
    assert account

    async def switched_source(*_args: Any) -> bytes:
        service.store.set_config("account", {**account, "imap_port": 1993})
        return _source_message()

    monkeypatch.setattr("local_host.mail_outbox.raw_mail", switched_source)
    with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
        await outbox.forward(["team@example.test"], "job-1", ["result"])
    assert not service.store.outbox_all() and not smtp.wires


@pytest.mark.asyncio
async def test_unscoped_records_stay_encrypted_until_proven_or_explicitly_restored(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, smtp, imap = workspace
    store = service.store
    original = store.config("account")
    assert original is not None
    _save_job(service, ["result"])
    to = ["team@example.test"]
    draft = await outbox.draft(to, "legacy", "private")
    forward = await outbox.forward(to, "job-1", ["result"])
    for record in store.outbox_all():
        del record["account_scope"]
        store.outbox_save(record)
    store.set_config("account", {**original, "imap_port": 1993})
    outbox.initialize()
    assert outbox.list() == []
    endpoint = dict(email_address=SENDER, imap_host="imap.example.test", imap_port=993)
    with pytest.raises(ValueError, match="screening_account_changed"):
        store.restore_legacy("outbox", draft["id"], **endpoint)
    store.set_config("account", original)
    assert outbox.list() == [forward]
    assert list(store.legacy_inventory()) == [
        ("outbox", draft["id"], draft["created_at"])
    ]
    with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
        await outbox.send(draft["id"], 1)
    store.restore_legacy("outbox", draft["id"], **endpoint)
    assert outbox.get(draft["id"]) == draft
    with pytest.raises(ValueError, match="legacy_record_unavailable"):
        store.restore_legacy("outbox", draft["id"], **endpoint)
    assert not smtp.wires and not imap.append_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "rcpt", "data", "imap"])
async def test_same_address_endpoint_switch_during_delivery(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    service, outbox, smtp, imap = workspace
    store = service.store
    original = store.config("account")
    assert original is not None

    def switch() -> None:
        store.set_config("account", {**original, "imap_host": "new.example.test"})

    if phase != "queued":
        cls, method = (FakeIMAP, "uid") if phase == "imap" else (FakeSMTP, phase)
        real = getattr(cls, method)

        def switch_after(*args: Any) -> Any:
            response = real(*args)
            switch()
            return response

        monkeypatch.setattr(cls, method, switch_after)
    _save_job(service, ["first", "second"])
    draft = await outbox.forward(["team@example.test"], "job-1", ["first", "second"])
    await outbox.send(draft["id"], 1)
    if phase == "queued":
        switch()
    await outbox.close()
    assert not outbox.list()
    assert imap.append_calls == 0
    store.set_config("account", original)
    first, second = outbox.get(draft["id"])["items"]
    assert second["error_code"] == "mail_outbox_account_changed"
    if phase in {"data", "imap"}:
        assert len(smtp.wires) == 1
        assert first["status"] == "sent" and first["sent_copy_status"] == "failed"
    else:
        assert not smtp.wires
        assert first["error_code"] == "mail_outbox_account_changed"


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
@pytest.mark.parametrize(
    ("states", "recovered", "after_retry", "smtp_count", "copy_count"),
    [
        (["pending"], "failed", "sent", 1, 1),
        (["sent"], "sent", "sent", 0, 1),
        (["sent", "pending"], "partial", "sent", 1, 2),
        (["sending", "pending"], "partial", "unknown", 1, 1),
        (["unknown"], "unknown", "unknown", 0, 0),
    ],
)
async def test_restart_rebuilds_sending_parent_and_waits_for_manual_retry(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    states: list[str],
    recovered: str,
    after_retry: str,
    smtp_count: int,
    copy_count: int,
) -> None:
    service, outbox, smtp, imap = workspace
    ids = [str(index) for index in range(len(states))]
    _save_job(service, ids)
    draft = await outbox.forward(["team@example.test"], "job-1", ids)
    record = service.store.outbox_get(draft["id"])
    assert record
    record["status"] = "sending"
    for item, status in zip(record["items"], states, strict=True):
        item["status"] = status
    service.store.outbox_save(record)
    restored = MailOutbox(service)
    restored.initialize()
    await restored.close()
    assert restored.get(record["id"])["status"] == recovered
    assert not smtp.wires and not imap.append_calls
    await restored.send(record["id"], 1)
    await restored.close()
    assert restored.get(record["id"])["status"] == after_retry
    assert len(smtp.wires) == smtp_count and imap.append_calls == copy_count


@pytest.mark.asyncio
async def test_unreadable_sent_folder_cannot_be_treated_as_an_empty_search(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, outbox, smtp, imap = workspace
    draft = await outbox.draft(["team@example.test"], "test", "body")
    with monkeypatch.context() as patch:
        patch.setattr(FakeIMAP, "uid", lambda *_: ("NO", [b"unavailable"]))
        await outbox.send(draft["id"], 1)
        await outbox.close()
    sent = outbox.get(draft["id"])
    assert sent["status"] == "sent" and sent["items"][0]["sent_copy_status"] == "failed"
    assert not imap.append_calls
    imap.message_ids.add(sent["items"][0]["message_id"])
    await outbox.send(draft["id"], 1)
    await outbox.close()
    assert outbox.get(draft["id"])["items"][0]["sent_copy_status"] == "saved"
    assert len(smtp.wires) == 1 and not imap.append_calls


@pytest.mark.asyncio
async def test_interrupted_append_can_only_be_verified_never_repeated(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
) -> None:
    service, outbox, smtp, imap = workspace
    draft = await outbox.draft(["team@example.test"], "test", "body")
    record = service.store.outbox_get(draft["id"])
    assert record
    record["status"] = "sending"
    record["items"][0].update(
        status="sent", _sent_copy_state="appending", _sent_folder="Sent"
    )
    service.store.outbox_save(record)
    outbox.initialize()
    assert outbox.get(record["id"])["status"] == "sent"
    for expected in ("unknown", "saved"):
        await outbox.send(record["id"], 1)
        await outbox.close()
        assert outbox.get(record["id"])["items"][0]["sent_copy_status"] == expected
        assert not smtp.wires and not imap.append_calls
        imap.message_ids.add(record["items"][0]["message_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [(), ("Company Mail",)])
async def test_connection_keeps_sent_attribute_but_explicit_folder_takes_priority(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    monkeypatch: pytest.MonkeyPatch,
    configured: tuple[str, ...],
) -> None:
    service, outbox, smtp, imap = workspace
    service.settings = replace(
        service.settings, outbound_folders=configured, imap_host="imap.example.test"
    )
    folders = [
        SimpleNamespace(name="Sent", folder_ref="Sent", selectable=True),
        SimpleNamespace(
            name="Company Mail", folder_ref='"Company Mail"', selectable=True
        ),
        SimpleNamespace(
            name="Envoyés",
            folder_ref="special",
            selectable=True,
            attributes=("\\Sent",),
        ),
    ]
    monkeypatch.setattr(imap, "list_folders", lambda _: folders, raising=False)
    await service.connect(SENDER, "mock-password")
    draft = await outbox.draft(["team@example.test"], "test", "body")
    await outbox.send(draft["id"], 1)
    await outbox.close()
    assert len(smtp.wires) == 1
    assert imap.append_folders == ['"Company Mail"' if configured else "special"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names", [["Presentations", "Unsent", "发送中"], ["Sent", "已发送"]]
)
async def test_missing_or_ambiguous_sent_folder_waits_for_explicit_resolution(
    workspace: tuple[ScreeningService, MailOutbox, FakeSMTPHub, FakeIMAPHub],
    names: list[str],
) -> None:
    service, outbox, smtp, imap = workspace
    account = service.store.config("account")
    assert account
    account["folders"] = [
        {"name": name, "folder_ref": name} for name in [*names, "INBOX", "Filed"]
    ]
    service.store.set_config("account", account)
    draft = await outbox.draft(["team@example.test"], "test", "body")
    await outbox.send(draft["id"], 1)
    await outbox.close()
    sent = outbox.get(draft["id"])
    assert (
        sent["status"] == "sent" and sent["items"][0]["sent_copy_status"] == "unknown"
    )
    assert not imap.append_calls
    service.settings = replace(service.settings, outbound_folders=("Filed",))
    await outbox.send(draft["id"], 1)
    await outbox.close()
    assert imap.append_folders == ["Filed"] and len(smtp.wires) == 1
    assert outbox.get(draft["id"])["items"][0]["sent_copy_status"] == "saved"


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
        item
        for item in service.store.outbox_all()
        if item["source_job_id"] == "job-legacy"
    ]
    assert len(imported) == 1
    assert imported[0]["status"] == "sent"
    assert imported[0]["source_result_ids"] == ["result-legacy"]
    assert imported[0]["items"][0]["sent_copy_status"] == "saved"
    assert restored.list() == [recovered]
    restored.initialize()
    assert len(service.store.outbox_all()) == 2
    assert restored.list() == [recovered]
    with pytest.raises(MailOutboxError, match="mail_outbox_account_changed"):
        restored.get(imported[0]["id"])
    await restored.close()
