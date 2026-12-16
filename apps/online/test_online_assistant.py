"""Offline coverage for the assistant. PostgreSQL is checked by the host integration suite."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from online_assistant import OnlineAssistant
from pilot_gateway import PilotGateway
from zhiziagent_core_sdk import PlatformPrincipal


def principal(user="alice", tenant="a"):
    return PlatformPrincipal(user, tenant, "member", ("mail.read",), ("mailhub",))


class Store:
    """Simulate revision checks, but exercise serialization and encryption end to end."""

    def __init__(self):
        self.rows = {}

    @asynccontextmanager
    async def _connect(self, *, tenant_id, subject_id):
        scope = (tenant_id, subject_id)

        async def execute(query, params):
            assert (params["tenant_id"], params["subject_id"]) == scope
            current = self.rows.get(scope)
            if str(query).startswith("SELECT"):
                return SimpleNamespace(first=lambda: current)
            if params["revision"] != (current.revision if current else 0):
                return SimpleNamespace(scalar_one_or_none=lambda: None)
            revision = params["revision"] + 1
            self.rows[scope] = SimpleNamespace(revision=revision, payload=params["payload"])
            return SimpleNamespace(scalar_one_or_none=lambda: revision)

        yield SimpleNamespace(execute=execute)

    _begin = _connect


@pytest.fixture
def host():
    gateway = AsyncMock()
    gateway.identify.return_value = [
        {"name": "北站", "summary": "提及验收", "todos": ["核对验收日期"], "sources": ["1"]}
    ]
    gateway.answer.return_value = "仅有验收线索"
    store = Store()
    assistant = OnlineAssistant(store, gateway, b"m" * 32)
    visible = {"a": "北站验收 [已隐去]", "b": "北站验收安排"}

    async def subjects(user, ids):
        return {mid: value for mid, value in visible.items() if mid in ids}

    assistant._subjects = subjects
    return assistant, gateway, store, visible


MAIL = [
    {
        "message_id": "a",
        "subject": "北站验收 private@example.org",
        "sender_address": "secret@example.org",
        "recipient_addresses": ["hidden@example.org"],
    }
]
UPDATED = [{"message_id": "b", "subject": "北站验收安排"}, *MAIL]


def schedule(project, title="Private check", due_at="2027-01-01T08:00:00+08:00", **extra):
    return json.dumps({"project_id": project, "title": title, "due_at": due_at, **extra})


@pytest.mark.asyncio
async def test_private_schedule_legacy_state_timezone_ordering_and_dismissal(host):
    assistant, gateway, store, _ = host
    user, check = principal(), AsyncMock()
    project = (await assistant.act(user, "track", "", MAIL, check))["projects"][0]["id"]
    revision, legacy = await assistant._load(user)
    del legacy["reminders"]
    await assistant._save(user, revision, legacy)
    assert (await assistant.state(user))["reminders"] == []
    first = await assistant.act(user, "schedule", schedule(project), [], check)
    (one,) = first["reminders"]
    assert one == {
        "id": one["id"],
        "project_id": project,
        "title": "Private check",
        "due_at": "2027-01-01T00:00:00+00:00",
    }
    assert b"Private check" not in store.rows["a", "alice"].payload
    earlier = schedule(project, "核对验收", "2026-12-31T21:30-02:00")
    second = await assistant.act(user, "schedule", earlier, [], check)
    two, existing = second["reminders"]
    assert existing == one and two["due_at"] == "2026-12-31T23:30:00+00:00"
    assert await assistant.state(user) == second
    for other in (principal("bob"), principal(tenant="b")):
        assert not (await assistant.state(other))["reminders"]
        with pytest.raises(HTTPException, match="mailhub_project_missing"):
            await assistant.act(other, "schedule", earlier, [], check)
        with pytest.raises(HTTPException, match="mailhub_reminder_missing"):
            await assistant.act(other, "dismiss", one["id"], [], check)
    gateway.answer.assert_not_awaited()
    await assistant.act(user, "ask", "进展？", MAIL, check)
    assert "Private check" not in str(gateway.answer.await_args)
    state = await assistant.act(user, "dismiss", one["id"], [], check)
    assert state["reminders"] == [two]
    assert (await assistant.state(user))["reminders"] == [two]
    with pytest.raises(HTTPException, match="mailhub_reminder_missing"):
        await assistant.act(user, "dismiss", one["id"], [], check)


@pytest.mark.asyncio
async def test_reminder_checks_ambiguous_input_duplicates_and_limit(host, monkeypatch):
    assistant, _, store, _ = host
    user, check = principal(), AsyncMock()
    project = (await assistant.act(user, "track", "", MAIL, check))["projects"][0]["id"]
    monkeypatch.setattr("online_assistant._REMINDER_LIMIT", 1)
    for invalid in (
        "not JSON",
        schedule(project)[:-1] + ', "title":"changed"}',
        schedule(project, user_id="other"),
        schedule(project, "   "),
        schedule(project, "a" * 101),
        schedule(project, "a\nb"),
        schedule(project, due_at="2027-01-01T11:00"),
        schedule(project, due_at="2027-02-29T11:00Z"),
        schedule(project, due_at="2027-01-01T11:00+05:60"),
        schedule(project, due_at="0001-01-01T00:00+08:00"),
        schedule(project, due_at=1700000000),
        schedule("not-an-id"),
    ):
        with pytest.raises(HTTPException, match="mailhub_reminder_invalid"):
            await assistant.act(user, "schedule", invalid, [], check)
    with pytest.raises(HTTPException, match="mailhub_reminder_invalid"):
        await assistant.act(user, "dismiss", "not-an-id", [], check)
    assert store.rows["a", "alice"].revision == 1
    saved = await assistant.act(user, "schedule", schedule(project), [], check)
    duplicate = schedule(project, " PRIVATE   check ", "2027-01-01T00:00:00.000Z")
    with pytest.raises(HTTPException, match="mailhub_reminder_duplicate"):
        await assistant.act(user, "schedule", duplicate, [], check)
    with pytest.raises(HTTPException, match="mailhub_reminder_limit"):
        await assistant.act(user, "schedule", schedule(project, "验收"), [], check)
    assert await assistant.state(user) == saved


@pytest.mark.asyncio
async def test_schedule_revision_fence_source_revocation_and_project_eviction(host):
    assistant, gateway, _, visible = host
    user, check = principal(), AsyncMock()
    project = (await assistant.act(user, "track", "", MAIL, check))["projects"][0]["id"]

    async def concurrent_edit():
        await assistant.act(user, "schedule", schedule(project), [], check)

    with pytest.raises(HTTPException, match="mailhub_assistant_changed"):
        await assistant.act(user, "schedule", schedule(project, "old"), [], concurrent_edit)
    assert [r["title"] for r in (await assistant.state(user))["reminders"]] == ["Private check"]

    async def revoke():
        del visible["a"]

    with pytest.raises(HTTPException, match="mail_selection_changed"):
        await assistant.act(user, "schedule", schedule(project, "new"), [], revoke)
    state = await assistant.state(user)
    assert not state["reminders"] and not state["projects"]
    state = await assistant.act(user, "update", "", UPDATED[:1], check)
    replacement = state["projects"][0]["id"]
    assert replacement != project and not state["reminders"]
    await assistant.act(user, "schedule", schedule(replacement), [], check)
    gateway.identify.return_value = [
        {"name": f"项目{i}", "summary": "待确认", "sources": ["1"], "todos": []} for i in range(50)
    ]
    visible["a"] = "北站验收 [已隐去]"
    state = await assistant.act(user, "update", "", UPDATED, check)
    assert len(state["projects"]) == 50 and not state["reminders"]
    assert not (await assistant._load(user))[1]["reminders"]


@pytest.mark.asyncio
async def test_explicit_memory_history_and_authenticated_encryption(host):
    assistant, gateway, store, _ = host
    user = principal()
    check = AsyncMock()
    state = await assistant.act(user, "remember", "关注北站", [], check)
    saved = state["memories"][0]
    assert (await assistant.act(user, "remember", "关注北站", [], check))["memories"] == [saved]
    assert not (await assistant.state(principal("bob")))["memories"]
    assert not (await assistant.state(principal(tenant="b")))["memories"]
    state = await assistant.act(user, "ask", "哪些要跟进？ me@example.org", MAIL, check)
    assert [r["role"] for r in state["chat"]] == ["user", "assistant"]
    _, question, context = gateway.answer.await_args.args
    assert "@" not in question + str(context)
    assert "关注北站" in str(context)
    assert (await assistant.state(user)) == state
    assert b"me@example.org" not in store.rows["a", "alice"].payload
    store.rows["a", "bob"] = store.rows["a", "alice"]
    with pytest.raises(HTTPException, match="mailhub_assistant_state_unavailable"):
        await assistant.state(principal("bob"))
    state = await assistant.act(user, "clear", "", [], check)
    assert state["memories"] == [saved] and not state["chat"]
    assert not (await assistant.act(user, "forget", saved["id"], [], check))["memories"]
    with pytest.raises(HTTPException, match="mailhub_memory_missing"):
        await assistant.act(user, "forget", saved["id"], [], check)


@pytest.mark.asyncio
async def test_opt_in_incremental_tracking_dedup_and_revoke(host):
    assistant, gateway, _, visible = host
    user = principal()
    check = AsyncMock()
    assert not (await assistant.act(user, "tick", "", MAIL, check))["tracking"]
    gateway.identify.assert_not_awaited()
    first = await assistant.act(user, "track", "", MAIL, check)
    assert first["tracking"] and first["projects"][0]["sources"] == [
        {"message_id": "a", "subject": visible["a"]}
    ]
    gateway.identify.assert_awaited_once_with(user, {"1": visible["a"]}, [])
    assert await assistant.act(user, "tick", "", MAIL, check) == first
    await assistant.act(user, "pause", "", [], check)
    await assistant.act(user, "tick", "", UPDATED, check)
    assert gateway.identify.await_count == 1
    second = await assistant.act(user, "update", "", UPDATED, check)
    assert not second["tracking"]
    assert gateway.identify.await_args.args[1:] == (
        {"1": visible["b"]},
        [{"name": "北站", "summary": "提及验收"}],
    )
    (project,) = second["projects"]
    assert project["id"] == first["projects"][0]["id"]
    assert project["todos"] == ["核对验收日期"]
    assert project["summary"] == "提及验收"
    assert [s["message_id"] for s in project["sources"]] == ["b", "a"]
    await assistant.act(user, "ask", "有进展吗", UPDATED, check)
    del visible["a"]
    state = await assistant.state(user)
    assert not state["chat"] and not state["projects"]


@pytest.mark.asyncio
async def test_rejected_batches_do_not_advance_or_commit(host):
    assistant, gateway, store, visible = host
    user = principal()
    check = AsyncMock()
    gateway.identify.return_value[0]["sources"] = ["2"]
    with pytest.raises(HTTPException, match="mailhub_gateway_invalid_result"):
        await assistant.act(user, "track", "", MAIL, check)
    assert not store.rows
    gateway.identify.return_value[0]["sources"] = ["1"]
    denied = AsyncMock(side_effect=[None, HTTPException(403, "revoked")])
    with pytest.raises(HTTPException, match="revoked"):
        await assistant.act(user, "track", "", MAIL, denied)
    assert not store.rows and gateway.identify.await_count == 2

    async def revoke(*args):
        visible.clear()
        return "不应写入"

    gateway.answer.side_effect = revoke
    with pytest.raises(HTTPException, match="mail_selection_changed"):
        await assistant.act(user, "ask", "进展", MAIL, check)
    assert not store.rows


@pytest.mark.asyncio
async def test_inflight_answer_cannot_restore_cleared_history(host):
    assistant, gateway, _, _ = host
    user = principal()
    check = AsyncMock()
    await assistant.act(user, "ask", "首次", MAIL, check)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_answer(*args):
        started.set()
        await release.wait()
        return "旧答复"

    gateway.answer.side_effect = slow_answer
    pending = asyncio.create_task(assistant.act(user, "ask", "再次", MAIL, check))
    await asyncio.wait_for(started.wait(), 2)
    await assistant.act(user, "clear", "", [], check)
    release.set()
    with pytest.raises(HTTPException, match="mailhub_assistant_changed"):
        await pending
    assert not (await assistant.state(user))["chat"]


@pytest.mark.asyncio
async def test_refresh_dedup_and_pause_during_inflight_tick(host):
    assistant, gateway, _, _ = host
    user = principal()
    check = AsyncMock()
    await assistant.act(user, "track", "", [], check)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_identify(*args):
        started.set()
        await release.wait()
        return []

    gateway.identify.side_effect = slow_identify
    pending = asyncio.create_task(assistant.act(user, "tick", "", MAIL, check))
    await asyncio.wait_for(started.wait(), 2)
    with pytest.raises(HTTPException, match="mailhub_assistant_busy"):
        await assistant.act(user, "update", "", MAIL, check)
    gateway.identify.assert_awaited_once()
    await assistant.act(user, "pause", "", [], check)
    release.set()
    with pytest.raises(HTTPException, match="mailhub_assistant_changed"):
        await pending
    assert not (await assistant.act(user, "tick", "", MAIL, check))["tracking"]
    gateway.identify.assert_awaited_once()


@pytest.mark.asyncio
async def test_forget_prevents_replay_and_clear_preserves_memory(host):
    assistant, gateway, _, _ = host
    user = principal()
    check = AsyncMock()
    saved = await assistant.act(user, "remember", "私人偏好", [], check)
    gateway.answer.return_value = "重复私人偏好"
    await assistant.act(user, "ask", "问一", [], check)
    await assistant.act(user, "ask", "问二", [], check)
    assert "私人偏好" in str(gateway.answer.await_args.args[2]["conversation"])
    forgotten = await assistant.act(user, "forget", saved["memories"][0]["id"], [], check)
    assert forgotten["chat"] and not forgotten["memories"]
    await assistant.act(user, "ask", "问三", [], check)
    assert "私人偏好" not in str(gateway.answer.await_args.args[2])


@pytest.mark.asyncio
async def test_real_frontdesk_only_accepts_provided_observations():
    pytest.importorskip("agentctl.frontdesk.coordinator")
    user = principal()
    gateway = PilotGateway(None, None)
    gateway.enabled = lambda u: u == user
    context = {"conversation": [], "evidence": {"1": {"label": "邮件主题：北站验收"}}}
    basis = {"kind": "observations", "observation_ids": ["1"]}
    answer = {"mode": "answer", "message": "提及验收", "response_basis": basis}
    gateway._complete = AsyncMock(return_value=json.dumps(answer))
    reply = await gateway.answer(user, "进展", context)
    assert "提及验收" in reply and "邮件主题：北站验收" in reply
    sent = json.loads(gateway._complete.await_args.args[2])
    assert sent["candidate_capabilities"] == [] and sent["discovery_budget"] == 0
    assert sent["read_assist"]["observations"][0]["invocation_id"] == "1"
    for patch in (
        {"response_basis": basis | {"observation_ids": ["2"]}},
        {"mode": "delegate"},
        {"proposed_invocations": [{"capability_id": "mail.send"}]},
        {"tool_calls": [{"name": "send"}]},
    ):
        gateway._complete.return_value = json.dumps(answer | patch)
        with pytest.raises(HTTPException, match="mailhub_gateway_invalid_result"):
            await gateway.answer(user, "进展", context)
    gateway._complete.side_effect = HTTPException(403, "mailhub_gateway_forbidden")
    with pytest.raises(HTTPException, match="mailhub_gateway_forbidden"):
        await gateway.answer(user, "进展", context)
