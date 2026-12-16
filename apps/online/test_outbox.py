"""Synthetic mailbox, in-memory transaction doubles and mocked SMTP only."""

import asyncio
import os
import smtplib
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from mail_sync import MailSync, _aad
from mailhub.domain import outbound_internet_message_id
from outbox import Outbox
from zhiziagent_core_sdk import PlatformPrincipal


@pytest.fixture
def sample(monkeypatch):
    smtp = MagicMock()
    monkeypatch.setattr(smtplib, "SMTP_SSL", smtp)
    client = smtp.return_value.__enter__.return_value
    user = PlatformPrincipal("alice", "org", "member", ("mail.read", "mail.execute"), ("mailhub",))
    cid = uuid4()
    sync = MailSync(Mock(), os.urandom(32), netease_domains=frozenset({"example.test"}))
    service = Outbox(sync)
    scope = {
        "tenant": user.tenant_id,
        "subject": user.user_id,
        "id": cid,
        "email": "a@example.test",
    }
    nonce = os.urandom(12)
    row = SimpleNamespace(
        email_address=scope["email"],
        credential_version=2,
        sealed_password=nonce + sync._cipher.encrypt(nonce, b"test-code", _aad(scope)),
        uid_validity="42",
        provider_message_ref="INBOX:42:1",
        sender_address="original@example.org",
        internet_message_id="<ref@example.org>",
    )
    service._binding = AsyncMock(return_value=row)
    service.detail.read = AsyncMock(
        return_value={
            "body_text": "原始邮件正文",
            "sender_address": row.sender_address,
            "subject": "原始邮件标题",
            "received_at": "2026-01-02T03:04:05Z",
            "issues": [],
            "attachments": [{"text": "private attachment"}],
        }
    )
    records = {}
    conn = AsyncMock()

    async def execute(stmt, params):
        sql = str(stmt)
        if "INSERT INTO mail_online_outbox" in sql:
            assert not {"body", "recipient", "password", "sealed_password"} & params.keys()
            record = SimpleNamespace(
                preview_id=params["key"],
                connection_id=params["id"],
                status="unknown",
                action=params["action"],
                created_at=datetime.now(UTC),
            )
            old = records.setdefault(params["key"], record)
            return Mock(one_or_none=Mock(return_value=record if old is record else None))
        assert "FROM mail_online_outbox" in sql
        return list(records.values())

    async def scalar(stmt, params):
        assert "UPDATE mail_online_outbox" in str(stmt)
        records[params["key"]].status = params["status"]
        return params["status"]

    conn.execute.side_effect = execute
    conn.scalar.side_effect = scalar

    @asynccontextmanager
    async def transaction(_):
        yield conn

    service._transaction = transaction
    draft = dict(
        session_id="session",
        connection_id=cid,
        action="compose",
        message_id=None,
        subject="验收安排",
        body="周二复核。",
        recipient="to+one@example.com",
        recheck=AsyncMock(),
    )

    async def prepare(**kwargs):
        return await service.prepare(user, **{**draft, **kwargs})

    async def send(preview, who=user, sid="session", check=None):
        return await service.send(
            who,
            session_id=sid,
            preview_id=UUID(preview["preview_id"]),
            recheck=check or AsyncMock(),
        )

    return SimpleNamespace(
        service=service,
        user=user,
        row=row,
        smtp=smtp,
        client=client,
        prepare=prepare,
        send=send,
        records=records,
        conn=conn,
    )


@pytest.mark.asyncio
async def test_only_confirmed_content_and_single_submission(sample):
    preview = await sample.prepare()
    sample.smtp.assert_not_called()
    assert not sample.records
    preview.update(recipient="other@example.org", subject="different", body="altered")
    receipt = await sample.send(preview)
    assert receipt["status"] == "accepted"
    assert [receipt] == await sample.service.history(sample.user)
    assert set(receipt) == {"preview_id", "connection_id", "action", "status", "created_at"}
    assert sample.smtp.call_args.args == ("smtp.qiye.163.com", 465)
    assert sample.smtp.call_args.kwargs["context"].check_hostname
    sample.client.login.assert_called_once_with(sample.row.email_address, "test-code")
    msg = sample.client.send_message.call_args.args[0]
    assert msg["From"] == sample.row.email_address
    assert msg["To"] == "to+one@example.com" and msg["Subject"] == "验收安排"
    assert msg.get_content().strip() == "周二复核。"
    assert not any(msg.get(h) for h in ("Cc", "Bcc", "In-Reply-To"))
    assert msg["Message-ID"] == outbound_internet_message_id(UUID(preview["preview_id"]))
    with pytest.raises(HTTPException, match="preview_unavailable"):
        await sample.send(preview)
    sample.client.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_reply_and_forward_use_owned_source(sample):
    mid = uuid4()
    with pytest.raises(HTTPException, match="invalid_request"):
        await sample.prepare(action="reply", message_id=mid)
    preview = await sample.prepare(action="reply", message_id=mid, recipient="")
    assert preview["recipient"] == sample.row.sender_address
    await sample.send(preview)
    msg = sample.client.send_message.call_args.args[0]
    assert msg["In-Reply-To"] == msg["References"] == sample.row.internet_message_id
    assert msg["To"] == sample.row.sender_address
    sample.service.detail.read.assert_not_awaited()
    preview = await sample.prepare(action="forward", message_id=mid)
    sample.service.detail.read.assert_awaited_once()
    assert "原始邮件正文" in preview["body"] and "private attachment" not in preview["body"]
    await sample.send(preview)
    msg = sample.client.send_message.call_args.args[0]
    assert msg.get_content().rstrip() == preview["body"]
    assert msg["In-Reply-To"] is None and not msg.is_multipart()
    sample.service.detail.read.return_value["issues"] = ["text_truncated_size_limit"]
    with pytest.raises(HTTPException, match="forward_incomplete"):
        await sample.prepare(action="forward", message_id=mid)
    sample.service.detail.read.return_value["issues"] = []
    sample.service.detail.read.return_value["body_text"] = ""
    with pytest.raises(HTTPException, match="forward_incomplete"):
        await sample.prepare(action="forward", message_id=mid)


@pytest.mark.asyncio
async def test_provider_routes_and_untrusted_reply_header(sample):
    assert sample.service._connector("a@gmail.com").smtp_host == "smtp.gmail.com"
    assert sample.service._connector("a@foxmail.com").smtp_host == "smtp.qq.com"
    with pytest.raises(HTTPException):
        sample.service._connector("a@custom.example")
    sample.row.internet_message_id = "<fake@example.org>\r\nBcc: other@example.org"
    preview = await sample.prepare(action="reply", message_id=uuid4(), recipient="")
    await sample.send(preview)
    msg = sample.client.send_message.call_args.args[0]
    assert msg["Bcc"] is None and msg["References"] is None and msg["In-Reply-To"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"recipient": "to@example.com,other@example.net"},
        {"recipient": "to@example.com\nBcc: x@example.com"},
        {"recipient": "to@example.com."},
        {"subject": "subject\r\nBcc:x"},
        {"subject": "=?utf-8?q?=0D=0A?="},
        {"subject": " "},
        {"subject": "x" * 201},
        {"body": "x" * 20_001},
        {"body": "x\0"},
        {"message_id": uuid4()},
        {"action": "reply"},
        {"action": "forward"},
        {"action": "bulk"},
    ],
)
@pytest.mark.asyncio
async def test_no_multi_recipient_header_injection_or_invalid_content(sample, changes):
    with pytest.raises(HTTPException, match="invalid_request"):
        await sample.prepare(**changes)
    sample.smtp.assert_not_called()


@pytest.mark.asyncio
async def test_no_cross_session_replay_expiry_or_stale_binding(sample, monkeypatch):
    preview = await sample.prepare()
    for fields in ({"tenant_id": "other"}, {"user_id": "other"}):
        with pytest.raises(HTTPException, match="preview_unavailable"):
            await sample.send(preview, replace(sample.user, **fields))
    with pytest.raises(HTTPException, match="preview_unavailable"):
        await sample.send(preview, sid="session2")
    sample.row.credential_version += 1
    with pytest.raises(HTTPException, match="connection_changed"):
        await sample.send(preview)
    preview = await sample.prepare()
    with pytest.raises(HTTPException, match="revoked"):
        await sample.send(
            preview, check=AsyncMock(side_effect=[None, HTTPException(403, "revoked")])
        )
    preview = await sample.prepare()
    monkeypatch.setattr("outbox.monotonic", lambda: float("inf"))
    with pytest.raises(HTTPException, match="preview_unavailable"):
        await sample.send(preview)
    assert not sample.records
    sample.smtp.assert_not_called()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (smtplib.SMTPRecipientsRefused({"to@example.org": "secret"}), "failed"),
        (smtplib.SMTPDataError(554, b"secret"), "failed"),
        (smtplib.SMTPAuthenticationError(535, b"secret"), "failed"),
        (TimeoutError("secret"), "unknown"),
        (smtplib.SMTPServerDisconnected("secret"), "unknown"),
        (ValueError("secret"), "unknown"),
    ],
)
@pytest.mark.asyncio
async def test_refusals_and_uncertainty_are_redacted_and_never_retried(sample, error, expected):
    sample.client.send_message.side_effect = error
    preview = await sample.prepare()
    receipt = await sample.send(preview)
    assert receipt["status"] == expected
    assert "secret" not in str(receipt)
    assert await sample.service.history(sample.user) == [receipt]
    with pytest.raises(HTTPException, match="preview_unavailable"):
        await sample.send(preview)
    sample.client.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_unknown_stays_durable_if_result_cannot_be_saved(sample):
    sample.conn.scalar.side_effect = HTTPException(503, "mailhub_database_not_ready")
    preview = await sample.prepare()
    key = UUID(preview["preview_id"])
    replay = sample.service._pending[key]
    receipt = await sample.send(preview)
    assert receipt["status"] == sample.records[key].status == "unknown"
    # Even a stale copy in memory cannot bypass the durable claim.
    sample.service._pending[key] = replay
    with pytest.raises(HTTPException, match="preview_unavailable"):
        await sample.send(preview)
    sample.client.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_cancellation_does_not_reopen_preview_or_drop_result(sample):
    started, finish = threading.Event(), threading.Event()

    def slow(*args):
        started.set()
        finish.wait(5)

    sample.client.send_message.side_effect = slow
    preview = await sample.prepare()
    task = asyncio.create_task(sample.send(preview))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        assert sample.records[UUID(preview["preview_id"])].status == "unknown"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(HTTPException, match="preview_unavailable"):
            await sample.send(preview)
        with pytest.raises(HTTPException, match="send_busy"):
            await sample.send(await sample.prepare())
    finally:
        finish.set()
        await asyncio.gather(*sample.service._running.values())
    assert sample.records[UUID(preview["preview_id"])].status == "accepted"
    sample.client.send_message.assert_called_once()
