"""Exercise the existing chat surface and its real isolated test store."""
import asyncio
import json

import pytest

from test_workspace_assist import answer, delegate, desk, screening, settings  # noqa: F401
from local_host import frontdesk
from local_host.ai import _ModelReply
from local_host.workspace_assist import ordinal_matches

pytestmark = pytest.mark.asyncio


async def test_read_metadata_and_untrusted_tool_output_never_become_grants(desk):
    chat, commands, _ = desk
    commands.extend([delegate("search", query="验收"), answer])
    response = await chat.send("查验收", run_id="e" * 32)
    report = response["assist"]
    assert report["model_calls"] == 2 and report["read_calls"] == 1
    assert report["receipts"][0]["coverage"] == "partial"
    assert report["response_basis"]["observation_ids"] == [report["receipts"][0]["invocation_id"]]
    assert "17号" not in json.dumps(report, ensure_ascii=False)
    assert chat.history()[-1]["run_id"] == "e" * 32
    assert chat.history()[-1]["continuation"]["run_id"] == "e" * 32
    state = chat.personal.state()
    state["temporary"] = True
    chat.personal.save(chat.personal.key(), state)
    commands.append(delegate("mail_plan", numbers=[1], objectives=["task"]))
    reply = await chat.send("就第一封")
    assert reply["frontdesk"] == "clarify"
    assert not chat.mailbox.original.called


async def test_swapped_source_or_era_cannot_resume(desk):
    chat, commands, _ = desk
    commands.extend([delegate("search", query="验收"), answer])
    await chat.send("查验收")
    state = chat._load_state()
    state["messages"][-1]["mail_sources"][0]["id"] = "a" * 64
    chat._save_state(state)
    commands.append(delegate("mail_plan", numbers=[1], objectives=["reply"]))
    assert (await chat.send("按第一封拟回复"))["frontdesk"] == "clarify"
    assert not chat.mailbox.original.called and not chat.mail.outbox.list()
    assert not ordinal_matches("按第二封建待办", [1])
    assert ordinal_matches("按第二封建待办", [2])


async def test_ordinary_chat_cancel_preserves_progress_without_action(desk, monkeypatch):
    chat, _, _ = desk
    ready = asyncio.Event()

    async def wait(**kwargs):
        ready.set()
        await asyncio.sleep(5)
        pytest.fail("continued after cancel")

    monkeypatch.setattr(frontdesk, "_request_chat_model", wait)
    task = asyncio.create_task(chat.send("请查验收", run_id="d" * 32))
    await asyncio.wait_for(ready.wait(), 3)
    assert chat.progress["id"] == "d" * 32 and chat.progress["stage"] == "分析请求与依据"
    chat.progress["cancelled"] = True
    chat.review_task.cancel()
    reply = await task
    assert reply["assist"]["stop_reason"] == reply["frontdesk"] == "cancelled"
    assert not chat.history() and not chat.mail.outbox.list()


async def test_faulty_gateway_cant_start_a_second_repair(desk):
    chat, commands, _ = desk
    commands.extend([{"bad": True}, {"bad": True}, delegate("memory")])
    response = await chat.send("查验收")
    assert response["frontdesk"] == "blocked"
    assert response["assist"]["stop_reason"] == "invalid_json"
    assert len(commands) == 1 and not chat.personal.state()["items"]


async def test_compatible_selected_outputs_combine_but_unknown_arguments_never_do(desk, monkeypatch):
    chat, _, _ = desk
    steps = [delegate("mail_plan", objectives=["task"])["proposed_invocations"][0],
             delegate("mail", objectives=["reply"])["proposed_invocations"][0]]

    async def model(**kwargs):
        return _ModelReply(json.dumps(dict(mode="delegate", message="核对",
                                          proposed_invocations=steps)), "stop")

    monkeypatch.setattr(frontdesk, "_request_chat_model", model)
    for unsafe in (False, True):
        if unsafe:
            steps[1]["arguments"]["to"] = "external@example.invalid"
        goals = []
        route, _ = await frontdesk.decide(chat.service.model_settings("chat"),
                                          "建待办并拟回复", {"selected_mail": {"count": 1}},
                                          objectives=goals)
        assert (route, goals) == (("clarify", []) if unsafe else ("mail_plan", ["task", "reply"]))
        assert not chat.mail.outbox.list()
