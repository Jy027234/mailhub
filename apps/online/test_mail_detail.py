"""Synthetic mail only. The optional local PostgreSQL test also fakes IMAP."""

import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from mail_detail import MailDetail, _extract, _parse_message
from mail_sync import MailSync, _aad
from mailhub.connectors.imap_inventory import ImapInventoryError, ImapMailboxReader
from mailhub.mime import MAX_MESSAGE_BYTES, MAX_SOURCE_CHARS
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from ocr import OcrConfig, extract_attachment
from sqlalchemy import text
from sqlalchemy.engine import make_url
from zhiziagent_core_sdk import PlatformPrincipal


@pytest.fixture
def sample():
    user = PlatformPrincipal(str(uuid4()), str(uuid4()), "member", ("mail.read",), ("mailhub",))
    cid = uuid4()
    scope = {"tenant": user.tenant_id, "subject": user.user_id, "id": cid, "email": "a@163.com"}
    reader = Mock()
    sync = MailSync(Mock(), os.urandom(32), reader_factory=reader)
    nonce = os.urandom(12)
    sealed = nonce + sync._cipher.encrypt(nonce, b"secret-code", _aad(scope))
    row = SimpleNamespace(
        connection_id=cid,
        email_address=scope["email"],
        revision=2,
        sealed_password=sealed,
        uid_validity="57",
        provider_message_ref="INBOX:57:42",
        subject="Recorded title",
        sender_address="sender@example.org",
        received_at=datetime.now(UTC),
    )
    service = MailDetail(sync)
    service._lookup = AsyncMock(return_value=row)
    return service, user, row, reader.return_value.fetch_by_uid


@pytest.mark.asyncio
async def test_read_uses_scoped_credentials_and_plain_text(sample):
    service, user, row, fetch = sample
    msg = EmailMessage()
    msg["Subject"] = "Not the recorded subject"
    msg.set_content(
        '<style>hide</style><p>正文 &amp; 内容</p><script>bad()</script><img src="http://bad">',
        subtype="html",
    )
    msg.add_attachment(b"", maintype="application", subtype="octet-stream", filename="empty")
    msg.add_attachment("<p>附件</p><script>js</script>", subtype="html", filename="../附件.html")
    msg.add_attachment(b"not-a-pdf", maintype="application", subtype="pdf", filename="broken.pdf")
    msg.add_attachment(b"png", maintype="image", subtype="png", filename="scan.png")
    fetch.return_value = msg.as_bytes()
    check = AsyncMock()
    mid = uuid4()
    result = await service.read(user, mid, check)
    assert check.await_count == 2 and service._lookup.await_count == 2
    fetch.assert_called_once_with(
        {"username": row.email_address, "password": "secret-code"},
        "INBOX",
        "57",
        42,
        max_bytes=MAX_MESSAGE_BYTES,
    )
    assert result["subject"] == row.subject
    assert result["sender_address"] == row.sender_address
    assert result["received_at"] == row.received_at.isoformat()
    assert result["body_text"] == "正文 & 内容"
    empty, html, pdf, image = result["attachments"]
    assert empty["size"] == 0 and empty["status"] == "unsupported"
    assert html == {
        "index": 2,
        "filename": "附件.html",
        "mime": "text/html",
        "size": len(msg.get_payload(2).get_payload(decode=True)),
        "status": "extracted",
        "text": "附件",
    }
    assert pdf["status"] in {"unreadable", "unsupported"}
    assert image["status"] == "needs_ocr"
    assert "secret-code" not in json.dumps(result)


def test_prefer_plain_and_bound_total_attachment_output():
    msg = EmailMessage()
    msg.set_content("1 < 2")
    msg.add_alternative("<p>HTML alternative</p>", subtype="html")
    msg.add_attachment("x" * (MAX_SOURCE_CHARS + 1), filename="long.txt")
    msg.add_attachment("more", filename="more.txt")
    result = _parse_message(msg.as_bytes())
    assert result["body_text"].strip() == "1 < 2"
    first, second = result["attachments"]
    assert first["status"] == second["status"] == "truncated"
    assert len(first["text"]) == MAX_SOURCE_CHARS and not second["text"]


def test_worker_timeout_never_forwards_credentials_or_diagnostics(monkeypatch):
    monkeypatch.setenv("MAILHUB_DATABASE_URL", "private")
    run = Mock(side_effect=subprocess.TimeoutExpired("private", 1))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(HTTPException, match="message_unreadable") as failure:
        _extract(b"private mail")
    assert "private" not in str(failure.value)
    assert "MAILHUB_DATABASE_URL" not in run.call_args.kwargs["env"]
    assert run.call_args.kwargs["stderr"] == subprocess.DEVNULL
    assert run.call_args.kwargs["timeout"] > 0


@pytest.mark.asyncio
async def test_ocr_selected_part_only_and_access_checks(sample, monkeypatch):
    detail, user, row, fetch = sample
    mid = uuid4()
    config = OcrConfig("https://parsecore.test", "synthetic")
    message = EmailMessage()
    message.set_content("private body")
    message.add_attachment(b"", maintype="image", subtype="jpeg")
    png = b"\x89PNG\r\n\x1a\nsynthetic"
    message.add_attachment(png, maintype="image", subtype="png", disposition="inline")
    message.add_attachment(b"third", maintype="image", subtype="png")
    fetch.return_value = message.as_bytes()
    recognize = AsyncMock(return_value={"text": "识别文字", "status": "extracted"})
    monkeypatch.setattr("ocr._recognize", recognize)
    check = AsyncMock()
    result = await detail.read(user, mid, check)
    assert result["attachments"][1]["index"] == 2
    assert await detail.raw(user, mid, check) == fetch.return_value
    recognize.assert_not_awaited()

    check.reset_mock()
    fetched = await extract_attachment(detail, user, mid, 2, check, config)
    assert fetched == {"index": 2, "text": "识别文字", "status": "extracted"}
    assert check.await_count == 3
    recognize.assert_awaited_once_with(config, user, "image/png", png)
    recognize.reset_mock()
    fetch.reset_mock()
    detail._lookup.return_value = None
    with pytest.raises(HTTPException, match="message_not_found"):
        await extract_attachment(detail, user, mid, 2, check, config)
    fetch.assert_not_called()
    detail._lookup.return_value = row
    # No upload if access expires or the mailbox changes during IMAP.
    denied = HTTPException(403, "session_changed")
    with pytest.raises(HTTPException, match="session_changed"):
        await extract_attachment(
            detail, user, mid, 2, AsyncMock(side_effect=[None, denied]), config
        )
    updated = SimpleNamespace(**{**vars(row), "revision": 3})
    detail._lookup.side_effect = [row, updated]
    with pytest.raises(HTTPException, match="connection_changed"):
        await extract_attachment(detail, user, mid, 2, check, config)
    recognize.assert_not_awaited()
    # A result must also be withheld after a mid-OCR rebind or session change.
    detail._lookup.side_effect = [row, row, updated]
    with pytest.raises(HTTPException, match="connection_changed"):
        await extract_attachment(detail, user, mid, 2, check, config)
    detail._lookup.side_effect = None
    with pytest.raises(HTTPException, match="session_changed"):
        await extract_attachment(
            detail, user, mid, 2, AsyncMock(side_effect=[None, None, denied]), config
        )
    assert recognize.await_count == 2
    assert await detail.raw(user, mid, check) == fetch.return_value


@pytest.mark.asyncio
async def test_raw_checks_server_uid_size_and_peek(sample, monkeypatch):
    service, user, _, _ = sample
    raw = b"Subject: X\r\n\r\n\x00\xff"
    client = Mock()
    client.select.return_value = "OK", [b"1"]
    client.response.return_value = "UIDVALIDITY", [b"57"]
    client.uid.side_effect = [
        ("OK", [f"1 (UID 42 RFC822.SIZE {len(raw)})".encode()]),
        ("OK", [(f"1 (UID 42 BODY[] {{{len(raw)}}}".encode(), raw), b")"]),
    ]
    monkeypatch.setattr(ImapMailboxReader, "_connect", lambda *args: client)
    service.sync._reader_factory = ImapMailboxReader
    assert await service.raw(user, uuid4(), AsyncMock()) == raw
    client.select.assert_called_once_with("INBOX", readonly=True)
    assert [c.args for c in client.uid.call_args_list] == [
        ("FETCH", "42", "(UID RFC822.SIZE)"),
        ("FETCH", "42", "(UID BODY.PEEK[])"),
    ]
    client.response.return_value = "UIDVALIDITY", [b"58"]
    with pytest.raises(HTTPException, match="connection_changed"):
        await service.raw(user, uuid4(), AsyncMock())
    assert client.uid.call_count == 2 and client.logout.call_count == 2


@pytest.mark.parametrize(
    "ref",
    ["INBOX:56:42", "INBOX:57:0", "INBOX:57:4294967296", "INBOX:57:42,*", "Sent:57:42"],
)
@pytest.mark.asyncio
async def test_stale_or_invalid_ref_never_reaches_mailbox(sample, ref):
    service, user, row, fetch = sample
    row.provider_message_ref = ref
    with pytest.raises(HTTPException, match="connection_changed"):
        await service.raw(user, uuid4(), AsyncMock())
    with pytest.raises(HTTPException, match="connection_changed"):
        await service.ensure_visible(user, uuid4())
    fetch.assert_not_called()


@pytest.mark.asyncio
async def test_deny_unknown_message_changed_session_or_rebind(sample):
    service, user, row, fetch = sample
    mid = uuid4()
    service._lookup.return_value = None
    with pytest.raises(HTTPException, match="message_not_found"):
        await service.raw(user, mid, AsyncMock())
    fetch.assert_not_called()
    service._lookup.return_value = row
    fetch.return_value = b"private"
    check = AsyncMock(side_effect=[None, HTTPException(403, "session_changed")])
    with pytest.raises(HTTPException, match="session_changed"):
        await service.raw(user, mid, check)
    for updated in (None, SimpleNamespace(**{**vars(row), "revision": 3})):
        service._lookup.side_effect = [row, updated]
        with pytest.raises(HTTPException, match="connection_changed"):
            await service.raw(user, mid, AsyncMock())


@pytest.mark.parametrize(
    ("code", "status", "public"),
    [
        ("imap_message_too_large", 413, "message_too_large"),
        ("imap_message_not_returned", 404, "message_not_found"),
        ("imap_auth_failed", 422, "imap_auth_failed"),
        ("imap_fetch_partial", 502, "imap_unavailable"),
        ("secret-code", 502, "imap_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_provider_error_is_redacted(sample, code, status, public):
    service, user, _, fetch = sample
    fetch.side_effect = ImapInventoryError(code)
    with pytest.raises(HTTPException) as failure:
        await service.read(user, uuid4(), AsyncMock())
    assert (failure.value.status_code, failure.value.detail) == (status, public)


@pytest.mark.skipif(not os.getenv("MAILHUB_CHECK_SYNC_URL"), reason="requires local sync role")
@pytest.mark.asyncio
async def test_postgres_detail_scope_and_revocation():
    from test_mail_sync import _delta

    url = os.environ["MAILHUB_CHECK_SYNC_URL"]
    parsed = make_url(url)
    if parsed.database != "mailhub_online_check" or parsed.host != "127.0.0.1" or parsed.query:
        raise ValueError("use an isolated local mailhub_online_check test database")
    repo = SqlAlchemyMailRepository.from_url(url, hide_parameters=True)
    factory = Mock()
    factory.return_value.read_new_headers.return_value = _delta("42", 99)
    fetch = factory.return_value.fetch_by_uid
    fetch.return_value = b"Subject: test\r\n\r\nmessage"
    user = PlatformPrincipal(str(uuid4()), str(uuid4()), "member", ("mail.*",), ("mailhub",))
    service = MailDetail(MailSync(repo, os.urandom(32), reader_factory=factory))
    try:
        await service.sync.bind(user, "test@163.com", "synthetic", AsyncMock())
        async with service.sync._transaction(user) as conn:
            mid, cid = (
                await conn.execute(text("SELECT message_id, connection_id FROM mail_messages"))
            ).one()
        for stranger in (
            replace(user, user_id=str(uuid4())),
            replace(user, tenant_id=str(uuid4())),
        ):
            with pytest.raises(HTTPException, match="message_not_found"):
                await service.raw(stranger, mid, AsyncMock())
        fetch.assert_not_called()
        assert await service.raw(user, mid, AsyncMock()) == fetch.return_value
        await service.ensure_visible(user, mid)
        await service.sync.disconnect(user, cid)
        with pytest.raises(HTTPException, match="message_not_found"):
            await service.ensure_visible(user, mid)
    finally:
        await repo.dispose()
