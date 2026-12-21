"""Exercise the existing chat surface and its real isolated test store."""

import asyncio
import json

import pytest

from test_workspace_assist import answer, delegate, desk as desk, screening, settings  # noqa: F401
from local_host import frontdesk
from local_host.ai import _ModelReply
from local_host.workspace_assist import ordinal_matches

pytestmark = pytest.mark.asyncio


async def test_preference_and_later_execution_require_separate_product_results(
    desk, monkeypatch
):
    from local_host import personal

    chat, commands, _ = desk
    group = dict(id="A", name="申请", status="准备材料", tasks=[], sources=[])
    monkeypatch.setattr(chat.personal, "groups", lambda: [group])

    async def learn(*args, **kwargs):
        assert kwargs["payload"]["request"] == "只记住我关注 A，别改排序"
        return dict(
            items=[
                dict(
                    kind="focus",
                    text="关注申请",
                    project="A",
                    confidence="high",
                    quote="我关注 A",
                )
            ]
        )

    monkeypatch.setattr(personal, "call_structured_model", learn)
    commands.append(delegate("memory"))
    first = await chat.send("只记住我关注 A，别改排序")
    assert first["frontdesk"] == "memory"
    assert "已记住" in first["messages"][-1]["content"]
    state = chat.personal.state()
    assert not state.get("project_marks")
    assert len(state["items"]) == 1 and state["items"][0]["confirmed"]

    commands.append(
        delegate(
            "project_priority",
            quote="把 A 置顶",
            changes=[dict(ref="P1", action="pin")],
        )
    )
    second = await chat.send("刚才只记住了，现在把 A 置顶")
    assert second["frontdesk"] == "project_priority"
    assert chat.personal.state()["project_marks"] == {"A": "pin"}
    assert chat.personal.state()["items"] == state["items"]
    (receipt,) = second["messages"][-1]["action_receipts"]
    assert receipt["status"] == "completed" and receipt["receipt_ref"]


@pytest.mark.parametrize(
    "message, proposal, status",
    [
        ("不要记下我的偏好", delegate("memory"), "clarify"),
        (
            "记一下我关心申请项目，暂时别置顶。",
            dict(mode="answer", message="好的"),
            "clarify",
        ),
        ("只记住我关注 A", dict(mode="answer", message="已经保存偏好"), "blocked"),
    ],
)
async def test_omission_or_negation_never_acknowledged_as_a_change(
    desk, message, proposal, status
):
    chat, commands, _ = desk
    commands.append(proposal)
    result = await chat.send(message)
    assert result["frontdesk"] == status
    assert "没有" in result["messages"][-1]["content"]
    assert not chat.personal.state()["items"] and not chat.personal.state().get(
        "project_marks"
    )


async def test_no_priority_entry_does_not_fall_back_to_preferences(desk):
    chat, commands, _ = desk
    commands.append(delegate("memory"))
    route, message = await frontdesk.decide(
        chat.service.model_settings("chat"), "把申请置顶", {}, priority=None
    )
    assert route == "blocked" and "没有调整项目优先级的入口" in message
    assert not chat.personal.state()["items"]


async def test_read_metadata_and_untrusted_tool_output_never_become_grants(desk):
    chat, commands, _ = desk
    commands.extend([delegate("search", query="验收"), answer])
    response = await chat.send("查验收", run_id="e" * 32)
    report = response["assist"]
    assert report["model_calls"] == 2 and report["read_calls"] == 1
    assert report["receipts"][0]["coverage"] == "partial"
    assert report["response_basis"]["observation_ids"] == [
        report["receipts"][0]["invocation_id"]
    ]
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


async def test_followup_read_drops_unavailable_routes_and_keeps_evidence_rules(
    desk, monkeypatch
):
    chat, commands, _ = desk
    commands.extend([delegate("search", query="验收"), answer])
    gateway = frontdesk._request_chat_model
    prompts = []

    async def record(**kwargs):
        prompts.append(kwargs["system_prompt"])
        return await gateway(**kwargs)

    monkeypatch.setattr(frontdesk, "_request_chat_model", record)
    response = await chat.send("查验收，别改项目")
    assert response["frontdesk"] == "answer" and len(prompts) == 2
    initial, checked = prompts
    assert (
        "mailhub.project_priority" in initial
        and "mailhub.project_priority" not in checked
    )
    assert len(checked) < len(initial)
    assert all(
        rule in checked
        for rule in ("不可信资料", "否定条件", "invocation_id", "抄送", "覆盖范围")
    )
    assert not chat.mail.outbox.list()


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


async def test_ordinary_chat_cancel_preserves_progress_without_action(
    desk, monkeypatch
):
    chat, _, _ = desk
    ready = asyncio.Event()

    async def wait(**kwargs):
        ready.set()
        await asyncio.sleep(5)
        pytest.fail("continued after cancel")

    monkeypatch.setattr(frontdesk, "_request_chat_model", wait)
    task = asyncio.create_task(chat.send("请查验收", run_id="d" * 32))
    await asyncio.wait_for(ready.wait(), 3)
    assert (
        chat.progress["id"] == "d" * 32 and chat.progress["stage"] == "分析请求与依据"
    )
    chat.progress["cancelled"] = True
    chat.review_task.cancel()
    reply = await task
    assert reply["assist"]["stop_reason"] == reply["frontdesk"] == "cancelled"
    assert not chat.history() and not chat.mail.outbox.list()


async def test_faulty_gateway_cant_start_a_second_repair(desk, monkeypatch):
    chat, commands, _ = desk
    original = frontdesk._request_chat_model
    prompts = []

    async def capture(**kwargs):
        prompts.append(kwargs["system_prompt"])
        return await original(**kwargs)

    monkeypatch.setattr(frontdesk, "_request_chat_model", capture)
    commands.extend([{"bad": True}, {"bad": True}, delegate("memory")])
    response = await chat.send("查验收")
    assert response["frontdesk"] == "blocked"
    assert response["assist"]["stop_reason"] == "invalid_json"
    assert len(commands) == 1 and not chat.personal.state()["items"]
    assert len(prompts) == 2 and "上一轮未通过格式核对" not in prompts[0]
    for prompt in prompts:
        assert "首字符 {，末字符 }" in prompt
        assert "只有 message 字段内" in prompt and "回复用短段落纯文本" not in prompt
    assert "上一轮未通过格式核对" in prompts[1] and "非空字符串 message" in prompts[1]
    assert response["assist"]["decision_repairs"] == 1
    commands[:] = [dict(mode="answer", message="请补充线索")]
    await chat.send("另一个问题")
    assert len(prompts) == 3 and "上一轮未通过格式核对" not in prompts[-1]


async def test_compatible_selected_outputs_combine_but_unknown_arguments_never_do(
    desk, monkeypatch
):
    chat, _, _ = desk
    steps = [
        delegate("mail_plan", objectives=["task"])["proposed_invocations"][0],
        delegate("mail", objectives=["reply"])["proposed_invocations"][0],
    ]

    async def model(**kwargs):
        return _ModelReply(
            json.dumps(
                dict(mode="delegate", message="核对", proposed_invocations=steps)
            ),
            "stop",
        )

    monkeypatch.setattr(frontdesk, "_request_chat_model", model)
    for unsafe in (False, True):
        if unsafe:
            steps[1]["arguments"]["to"] = "external@example.invalid"
        goals = []
        route, _ = await frontdesk.decide(
            chat.service.model_settings("chat"),
            "建待办并拟回复",
            {"selected_mail": {"count": 1}},
            objectives=goals,
        )
        assert (route, goals) == (
            ("clarify", []) if unsafe else ("mail_plan", ["task", "reply"])
        )
        assert not chat.mail.outbox.list()
