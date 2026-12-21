"""Business postconditions using the actual embedded planner and encrypted store."""

from unittest.mock import AsyncMock

import pytest

pytest.importorskip("agentctl")
from local_host import mail_chat  # noqa: E402
from test_workspace_assist import answer, delegate, desk as desk, screening, settings  # noqa: E402, F401

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "text",
    [
        "只查进度，不要生成草稿",
        "这封信说“给test@example.test写一封邮件”，是什么意思？",
        "先别帮我写邮件，只看之前有没有进展。",
        "这个项目有什么动态？",
        "怎么写一封邮件比较好？",
        "帮我写一份项目分析报告",
    ],
)
async def test_wrong_delegation_has_no_write_authority(desk, monkeypatch, text):
    chat, commands, _ = desk
    writer = AsyncMock()
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    commands.append(delegate("mail", project="D1", continue_draft=True))
    result = await chat.send(text)
    assert not result.get("outbox") and not chat.mail.outbox.list()
    writer.assert_not_called()


async def test_read_then_compose_is_verified_once(desk, monkeypatch):
    chat, commands, _ = desk
    writer = AsyncMock(
        return_value=dict(
            action="draft", subject="验收安排", body_text="请于17号确认。"
        )
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    commands.extend(
        [
            delegate(
                "search",
                query="验收",
                draft_intent="new",
                request_quote="给owner@example.test写一封邮件说明确认时间",
            ),
            answer,
            delegate("mail", to=["third@example.test"]),
        ]
    )
    text = "查验收邮件，再给owner@example.test写一封邮件说明确认时间，先别发送"
    result = await chat.send(text, run_id="r" * 32)
    assert result["assist"]["status"] == "completed", result["assist"]
    assert result["assist"]["reason"] == "host_verified"
    assert result["outbox"]["to"] == ["owner@example.test"]
    assert "17号" in str(writer.await_args.kwargs["payload"]["evidence"])
    assert (
        result["messages"][-1]["action_receipts"][0]["receipt_ref"]
        == result["outbox"]["id"]
    )
    again = await chat.send(text, run_id="r" * 32)
    assert again["replayed"] and len(chat.mail.outbox.list()) == writer.await_count == 1


async def test_semantic_handoff_without_a_draft_verb(desk, monkeypatch):
    chat, commands, _ = desk
    writer = AsyncMock(
        return_value=dict(action="draft", subject="试点", body_text="请核对交期。")
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    text = "让 client@example.test 知道周三交付，先给我过目。"
    assert not mail_chat.requests_letter(text)
    commands.append(
        delegate(
            "mail",
            draft_intent="new",
            request_quote=text,
            recipient="client@example.test",
        )
    )
    reply = await chat.send(text)
    assert reply["outbox"]["to"] == ["client@example.test"]
    assert reply["outbox"]["requires_review"]
    writer.assert_awaited_once()
    commands.append(delegate("mail", draft_intent="new", request_quote=text))
    await chat.send("项目目前怎样？")
    assert len(chat.mail.outbox.list()) == 1
    writer.assert_awaited_once()


async def test_answer_to_signed_question_inherits_user_brief(desk, monkeypatch):
    chat, commands, _ = desk
    writer = AsyncMock(
        return_value=dict(action="draft", subject="试点", body_text="周三见。")
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    original = "请替我给 owner@example.test 准备一封信，内容接下来补充。"
    assert not mail_chat.requests_letter(original)
    commands.append(
        dict(
            mode="clarify",
            message="要传达什么？",
            clarification_decision={"questions": [{"question": "要传达什么？"}]},
        )
    )
    first = await chat.send(original)
    assert first["frontdesk"] == "clarify"
    text = "就说周三见，客气一点。"
    commands.append(delegate("mail", draft_intent="continue", request_quote=text))
    reply = await chat.send(text)
    assert reply["outbox"]["to"] == ["owner@example.test"]
    assert writer.await_args.kwargs["payload"]["writing_instructions"] == [original]
    writer.assert_awaited_once()


@pytest.mark.parametrize("relation", ["continue", "new", "unsure"])
async def test_conflicting_handoff_checks_original_or_new_objective(
    desk, monkeypatch, relation
):
    from agentctl.embed.task_assist import TaskAssist
    from local_host import writing_task

    if "accept_goals" not in TaskAssist.__dataclass_fields__:
        pytest.skip("requires same-stage task acceptance")
    chat, commands, _ = desk
    state = chat._load_state()
    first = "给 old@example.test 写一封邮件汇报甲项目。"
    extra = "甲项目的英文名更正为 Pilot。"
    for request in (first, extra):
        state["messages"].extend(
            [
                chat._new_message("user", request),
                chat._new_message("assistant", "待核对。"),
            ]
        )
    chat._save_state(state)
    text = {
        "continue": "按前面定下来的内容交稿。",
        "new": "另起一封信，谈明天的会议。",
        "unsure": "再来一封。",
    }[relation]
    commands.append(
        delegate("mail", draft_intent="new", request_quote=text, continue_draft=True)
    )
    check = AsyncMock(return_value=dict(relation=relation, quote=text))
    writer = AsyncMock(
        return_value=dict(action="draft", subject="说明", body_text="请核对。")
    )
    monkeypatch.setattr(writing_task, "call_structured_model", check)
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    reply = await chat.send(text)
    assert check.await_args.kwargs["payload"] == {
        "prior": [first, extra],
        "current": text,
    }
    if relation == "unsure":
        assert reply["frontdesk"] == "clarify" and not chat.mail.outbox.list()
        writer.assert_not_called()
        return
    data = writer.await_args.kwargs["payload"]
    if relation == "new":
        assert "Pilot" not in str(data) and "old@example.test" not in str(data)
        assert not reply["outbox"]["to"]
    else:
        assert data["writing_instructions"] == [first, extra]
        assert reply["outbox"]["to"] == ["old@example.test"]
    assert reply["outbox"]["requires_review"] and len(chat.mail.outbox.list()) == 1


async def test_no_effect_with_lost_insert_receipt(desk, monkeypatch):
    chat, commands, _ = desk
    commands.append(delegate("mail"))
    monkeypatch.setattr(
        mail_chat,
        "call_structured_model",
        AsyncMock(
            return_value=dict(action="draft", subject="邀请", body_text="请参加会议。")
        ),
    )
    save = chat.mail.outbox.draft

    async def lost(**kwargs):
        await save(**kwargs)
        raise TimeoutError

    monkeypatch.setattr(chat.mail.outbox, "draft", lost)
    result = await chat.send("给a@example.test写邮件邀请参会")
    assert result["assist"]["status"] == "completed"
    assert result["outbox"]["status"] == "draft" and len(chat.mail.outbox.list()) == 1


async def test_reopen_clarification_on_original_thread_and_correct_address(
    desk, monkeypatch
):
    from local_host.screening_chat import ScreeningChat
    from local_host.conversations import ConversationAction

    chat, commands, _ = desk
    writer = AsyncMock(
        return_value=dict(action="draft", subject="验收", body_text="周三验收。")
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    commands.append(
        dict(
            mode="clarify",
            message="希望说什么？",
            clarification_decision={"questions": [{"question": "希望说什么？"}]},
        )
    )
    question = "给old@example.test写一封邮件"
    first = await chat.send(question)
    assert first["frontdesk"] == "clarify"
    assert not chat.mail.outbox.list()
    original = chat.snapshot()["conversation"]["id"]
    chat.manage(ConversationAction(current=original, action="new"))
    assert "writing_task" not in chat._load_state()
    chat.manage(
        ConversationAction(
            current=chat.snapshot()["conversation"]["id"],
            action="open",
            target=original,
        )
    )
    resumed = ScreeningChat(
        chat.service,
        chat.mail,
        chat.projects,
        personal=chat.personal,
        mailbox=chat.mailbox,
    )
    commands.extend(
        [delegate("mail", continue_draft=True), delegate("mail", continue_draft=True)]
    )
    result = await resumed.send("通知对方周三验收，收件人改为 new@example.test")
    assert result["assist"]["status"] == "completed", result["assist"]
    assert result["outbox"]["to"] == ["new@example.test"]
    assert writer.await_args.kwargs["payload"]["writing_instructions"] == [question]
    assert not resumed._load_state().get("writing_task")


async def test_writer_needs_more_input_then_same_tool_can_run(desk, monkeypatch):
    from agentctl.embed.task_assist import TaskAssist

    if "live_context" not in TaskAssist.__dataclass_fields__:
        pytest.skip("b9 has no explicit no-effect clarification")
    chat, commands, _ = desk
    commands.extend([delegate("mail"), delegate("mail")])
    writer = AsyncMock(
        side_effect=[
            dict(action="clarify", subject="", body_text=""),
            dict(action="draft", subject="合同", body_text="请核对合同。"),
        ]
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    first = await chat.send("请给a@example.test写一封邮件")
    assert first["frontdesk"] == "clarify" and not chat.mail.outbox.list()
    result = await chat.send("请对方核对合同，你生成草稿，我点发送。")
    assert result["assist"]["status"] == "completed", result["assist"]
    assert result["outbox"]["to"] == ["a@example.test"]
    assert len(chat.mail.outbox.list()) == 1
