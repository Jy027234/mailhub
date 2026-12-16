"""No live IMAP traffic. Opt-in integration uses only a disposable local database."""

import asyncio
import imaplib
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from mail_sync import MailSync, _aad
from mailhub.connectors.imap_inventory import (
    HeaderDelta,
    ImapInventoryError,
    MessageHeader,
)
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from sqlalchemy import text
from sqlalchemy.engine import make_url
from zhiziagent_core_sdk import PlatformPrincipal

SCOPE = {"tenant": "org", "subject": "alice", "id": uuid4(), "email": "alice@company.test"}


def _delta(validity="1", *uids):
    return HeaderDelta(
        validity,
        tuple(
            MessageHeader(
                uid,
                42,
                f"Subject {uid}",
                "sender@example.org",
                None,
                datetime.now(UTC),
                None,
                None,
            )
            for uid in uids
        ),
        16,
        12,
        3,
        1,
    )


def test_password_bound_to_identity_and_ciphertext():
    service = MailSync(Mock(), os.urandom(32))
    nonce = os.urandom(12)
    sealed = nonce + service._cipher.encrypt(nonce, b"test-code", _aad(SCOPE))
    assert service._open(SCOPE, sealed) == "test-code"
    for name in SCOPE:
        with pytest.raises(HTTPException, match="mailhub_sync_key_invalid"):
            service._open({**SCOPE, name: "other"}, sealed)
    with pytest.raises(HTTPException, match="mailhub_sync_key_invalid"):
        service._open(SCOPE, sealed[:-1])
    with pytest.raises(ValueError):
        MailSync(Mock(), b"short")


@pytest.mark.asyncio
async def test_fixed_destinations_and_retry():
    reader = Mock()
    reader.return_value.read_new_headers.side_effect = [TimeoutError("secret"), _delta()]
    service = MailSync(
        Mock(), os.urandom(32), reader_factory=reader, netease_domains=frozenset(["company.test"])
    )
    assert service._endpoint("me@163.com") == ("imap.163.com", 993)
    for address in ("a@evil.test", "a@company.test:993", "a@evil.test@company.test"):
        with pytest.raises(HTTPException) as failure:
            await service.bind(Mock(), address, "test-code", AsyncMock())
        assert failure.value.status_code == 422
    reader.assert_not_called()
    check = AsyncMock()
    delta = await service._fetch(Mock(), {**SCOPE, "revision": None}, "test-code", "1", {1}, check)
    assert delta == _delta()
    check.assert_awaited_once()
    reader.assert_called_with("imap.qiye.163.com", imap_port=993, timeout_seconds=12)
    reader.return_value.read_new_headers.assert_called_with(
        {"username": SCOPE["email"], "password": "test-code"},
        "INBOX",
        validity="1",
        registered={1},
    )


def _refuse(*args, **kwargs):
    raise ImapInventoryError("imap_provider_unavailable") from imaplib.IMAP4.error("test-code")


@pytest.mark.asyncio
async def test_auth_denial_is_redacted_without_retry():
    reader = Mock()
    reader.return_value.read_new_headers.side_effect = _refuse
    service = MailSync(Mock(), os.urandom(32), reader_factory=reader)
    with pytest.raises(HTTPException) as error:
        await service._fetch(
            Mock(), {**SCOPE, "email": "a@163.com"}, "test-code", None, set(), AsyncMock()
        )
    assert error.value.detail == "imap_auth_failed"
    reader.assert_called_once()


@pytest.mark.asyncio
async def test_cancellation_does_not_release_network_slot_early():
    started, finish = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        started.set()
        finish.wait(5)
        return _delta()

    reader = Mock()
    reader.return_value.read_new_headers.side_effect = slow
    service = MailSync(Mock(), os.urandom(32), reader_factory=reader)
    scope = {**SCOPE, "email": "a@163.com"}
    task = asyncio.create_task(service._read(scope, "test-code", None, set()))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(HTTPException, match="sync_busy"):
            await service._read(scope, "test-code", None, set())
    finally:
        finish.set()
        async with asyncio.timeout(3):
            while service._running:
                await asyncio.sleep(0.01)


@pytest.mark.skipif(not os.getenv("MAILHUB_CHECK_SYNC_URL"), reason="requires local sync role")
@pytest.mark.asyncio
async def test_postgres_binding_sync_and_revocation():
    url = os.environ["MAILHUB_CHECK_SYNC_URL"]
    parsed = make_url(url)
    if parsed.database != "mailhub_online_check" or parsed.host != "127.0.0.1" or parsed.query:
        raise ValueError("use an isolated local mailhub_online_check test database")
    repo = SqlAlchemyMailRepository.from_url(url, pool_size=1, max_overflow=0, hide_parameters=True)
    factory = Mock()
    read = factory.return_value.read_new_headers
    read.return_value = _delta("1", 4, 4, 5)
    user = PlatformPrincipal(str(uuid4()), str(uuid4()), "member", ("mail.*",), ("mailhub",))
    other = replace(user, user_id=str(uuid4()))
    check = AsyncMock()
    service = MailSync(repo, os.urandom(32), reader_factory=factory)
    address = "me@163.com"

    async def refs(owner):
        async with repo._connect(tenant_id=owner.tenant_id, subject_id=owner.user_id) as db:
            # Deliberately omit WHERE to exercise the role's restrictive RLS policies.
            return set(await db.scalars(text("SELECT provider_message_ref FROM mail_messages")))

    try:
        await service.check_ready()
        result = await service.bind(user, address, "original-test-code", check)
        cid = UUID(result["connection_id"])
        assert result["remaining"] == 4 and result["error"] is None
        assert await refs(user) == {"INBOX:1:4", "INBOX:1:5"}
        assert not await refs(other)
        for stranger in (other, replace(user, tenant_id=str(uuid4()))):
            assert not await service.states(stranger)
            with pytest.raises(HTTPException, match="connection_not_found"):
                await service.sync(stranger, cid, check)
            with pytest.raises(HTTPException, match="connection_not_found"):
                await service.disconnect(stranger, cid)
            async with repo._connect(
                tenant_id=stranger.tenant_id, subject_id=stranger.user_id
            ) as db:
                assert not await db.scalar(text("SELECT sealed_password FROM mail_online_sync"))
        second = await service.bind(other, address, "other-code", check)
        assert second["connection_id"] != str(cid)
        async with repo._connect(tenant_id=user.tenant_id, subject_id=user.user_id) as db:
            sealed = await db.scalar(text("SELECT sealed_password FROM mail_online_sync"))
            assert b"original-test-code" not in sealed
        rebound = await service.bind(user, address.upper(), "replacement-test-code", check)
        assert rebound["connection_id"] == str(cid)
        assert read.call_args.kwargs == {"validity": "1", "registered": {4, 5}}
        read.return_value = _delta("2", 4, 6)
        await service.sync(user, cid, check)
        assert read.call_args.args[0]["password"] == "replacement-test-code"
        assert await refs(user) == {"INBOX:2:4", "INBOX:2:6"}
        assert await refs(other) == {"INBOX:1:4", "INBOX:1:5"}
        read.side_effect = TimeoutError("private detail")
        with pytest.raises(HTTPException, match="imap_unavailable"):
            await service.sync(user, cid, check)
        assert (await service.states(user))[str(cid)]["error"] == "imap_unavailable"
        read.side_effect = _refuse
        with pytest.raises(HTTPException, match="imap_auth_failed"):
            await service.sync(user, cid, check)
        assert (await service.states(user))[str(cid)]["error"] == "imap_auth_failed"
        read.side_effect = None
        read.return_value = _delta("2", 7)
        recovered = await service.bind(user, address, "renewed-test-code", check)
        assert recovered["error"] is None
        read.return_value = _delta("3", 8)
        denied = AsyncMock(side_effect=HTTPException(403, "session_changed"))
        with pytest.raises(HTTPException, match="session_changed"):
            await service.sync(user, cid, denied)
        assert await refs(user) == {"INBOX:2:4", "INBOX:2:6", "INBOX:2:7"}

        async def disconnect_during_read():
            await service.disconnect(user, cid)

        with pytest.raises(HTTPException, match="connection_changed"):
            await service.sync(user, cid, disconnect_during_read)
        assert not await service.states(user)
        with pytest.raises(HTTPException, match="connection_not_found"):
            await service.sync(user, cid, check)
        assert (await service.bind(user, address, "fresh-code", check))["connection_id"] == str(cid)
        assert await refs(user) == {"INBOX:3:8"}
    finally:
        await repo.dispose()
