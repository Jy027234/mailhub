from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from browser_auth import BrowserSessions, Session
from fastapi import HTTPException
from offline import Grant
from workspace_jobs import WorkspaceJobs
from zhiziagent_core_sdk import (
    AgentctlProductConnection,
    AsyncAgentctlIdentity,
    CoreSDKError,
    PlatformPrincipal,
)


def _setup():
    principal = PlatformPrincipal(
        "member", "team", "member", ("mail.read", "mail.connect"), ("mailhub",)
    )
    browser = BrowserSessions(AsyncMock(), frozenset(["team"]), "https://mailhub.test")
    browser.core.introspect_user.return_value = principal
    browser.sessions["active"] = Session("synthetic", "member", "team", monotonic() + 300)
    sync = AsyncMock()
    sync.states.return_value = {
        str(uuid4()): {"error": None},
        str(uuid4()): {"error": "imap_auth_failed"},
    }
    assistant = AsyncMock()
    assistant.state.return_value = {"tracking": True}
    gateway = MagicMock()
    gateway.enabled.return_value = True
    return WorkspaceJobs(MagicMock(), sync, assistant, gateway), browser, principal


@pytest.mark.asyncio
async def test_bound_job_rechecks_user_and_skips_duplicate_sessions():
    jobs, browser, principal = _setup()
    browser.sessions["duplicate"] = replace(browser.sessions["active"], token="second")
    browser.sessions["expired"] = replace(browser.sessions["active"], expires=0)
    with patch("workspace_jobs.recent_messages", new=AsyncMock(return_value={"data": []})):
        await jobs.cycle(browser)
        assert "expired" not in browser.sessions
        jobs.sync.sync.assert_awaited_once()
        jobs.assistant.act.assert_awaited_once()
        assert jobs.assistant.act.await_args.args[:2] == (principal, "tick")
        browser.core.introspect_user.return_value = replace(principal, apps=())
        await jobs.cycle(browser)
        assert jobs.sync.sync.await_count == jobs.assistant.act.await_count == 1


@pytest.mark.asyncio
async def test_logout_during_read_blocks_persistence_and_followup():
    jobs, browser, _ = _setup()
    saved = []

    async def disconnect(user, connection, recheck):
        browser.sessions.clear()
        await recheck()
        saved.append(connection)

    jobs.sync.sync.side_effect = disconnect
    await jobs.cycle(browser)
    jobs.sync.sync.assert_awaited_once()
    assert not saved
    jobs.assistant.act.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_member_and_paused_projects_do_no_external_work():
    jobs, browser, user = _setup()
    browser.core.introspect_user.return_value = replace(user, permissions=("mail.read",))
    jobs.assistant.state.return_value = {"tracking": False}
    await jobs.cycle(browser)
    jobs.sync.states.assert_not_awaited()
    jobs.assistant.act.assert_not_awaited()


def _granted():
    jobs, browser, user = _setup()
    grant = Grant("team", "member", uuid4(), datetime.now(UTC) + timedelta(days=7))
    operation = "model_gateway.complete"
    connection = AgentctlProductConnection(
        "gateway", "mailhub", "synthetic-service", (operation,), operation
    )
    jobs.gateway.identities.return_value = {"team": AsyncAgentctlIdentity(browser.core, connection)}
    browser.core.request_json.return_value = {
        "user_id": user.user_id,
        "tenant_id": user.tenant_id,
        "product_id": "mailhub",
        "permissions": list(user.permissions),
    }
    jobs.offline.discover = AsyncMock(return_value=[grant])
    jobs.offline._current = AsyncMock(return_value=grant)
    return jobs, browser, user, grant


@pytest.mark.asyncio
async def test_consent_survives_logout_without_duplicate_work_or_session_reuse():
    jobs, browser, user, _ = _granted()
    with patch("workspace_jobs.recent_messages", new=AsyncMock(return_value={"data": []})):
        await jobs.cycle(browser)
        jobs.sync.sync.assert_awaited_once()
        jobs.assistant.act.assert_awaited_once()
        browser.sessions.clear()
        browser.core.introspect_user.reset_mock()
        await jobs.cycle(browser)
        assert jobs.sync.sync.await_count == jobs.assistant.act.await_count == 2
        assert jobs.sync.sync.await_args.args[0] == replace(user, role="delegated")
        browser.core.introspect_user.assert_not_awaited()
        assert browser.core.request_json.await_count >= 4
        browser.core.request_json.assert_called_with(
            "POST",
            "/integration-connections/gateway/mailhub-access",
            headers={"Authorization": "Bearer synthetic-service"},
            json={"subject_user_id": "member", "subject_tenant_id": "team"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("renew", [False, True])
async def test_cancelled_grant_blocks_pending_write_even_if_reenabled(renew):
    jobs, browser, _, grant = _granted()
    browser.sessions.clear()
    saved = []

    async def revoke(user, cid, recheck):
        jobs.offline._current.return_value = replace(grant, grant_id=uuid4()) if renew else None
        await recheck()
        saved.append(cid)

    jobs.sync.sync.side_effect = revoke
    await jobs.cycle(browser)
    jobs.sync.sync.assert_awaited_once()
    assert not saved
    jobs.assistant.state.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mismatch",
    [
        {"user_id": "other"},
        {"tenant_id": "other"},
        {"product_id": "other"},
        {"permissions": ["*"]},
        {"permissions": ["mail.read"]},
        {"permissions": ["mail.connect"]},
        None,
    ],
)
async def test_unverified_delegation_cannot_be_created_or_used(mismatch):
    jobs, browser, user, grant = _granted()
    browser.sessions.clear()
    if mismatch:
        browser.core.request_json.return_value.update(mismatch)
    else:
        browser.core.request_json.side_effect = CoreSDKError("unavailable", status_code=404)
    assert await jobs.offline.status(user) == {
        "available": False,
        "enabled": True,
        "expires_at": grant.expires_at.isoformat(),
    }
    with pytest.raises(HTTPException, match="offline_unavailable"):
        await jobs.offline.set_enabled(user, True, AsyncMock())
    await jobs.cycle(browser)
    jobs.sync.states.assert_not_awaited()
    jobs.assistant.state.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_remains_available_for_reader_without_gateway():
    jobs, browser, user, _ = _granted()
    jobs.gateway.identities.return_value = {}
    user = replace(user, permissions=("mail.read",))
    jobs.offline._current.return_value = None
    check = AsyncMock()
    with patch.object(jobs.offline, "_transaction") as transaction:
        conn = transaction.return_value.__aenter__.return_value
        conn.execute = AsyncMock()
        with pytest.raises(HTTPException, match="mail_connect_required"):
            await jobs.offline.set_enabled(user, True, check)
        transaction.assert_not_called()
        result = await jobs.offline.set_enabled(user, False, check)
        assert result == {"available": False, "enabled": False, "expires_at": None}
        transaction.assert_called_once_with("team", "member")
        assert conn.execute.await_args.args[1] == {"tenant": "team", "subject": "member"}
    check.assert_awaited_once()
    browser.core.request_json.assert_not_awaited()
