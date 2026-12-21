"""Recover committed chat drafts using only the isolated encrypted test store."""

from unittest.mock import AsyncMock

import pytest

from local_host import frontdesk
from local_host.conversations import ConversationAction
from local_host.mail_outbox import MailOutboxError
from local_host.resume_screening import ScreeningError
from local_host.screening_chat import ScreeningChat
from local_host.selected_mail import MailSelection
from test_assist_recovery import FIRST, REQUEST, desk as desk
from test_chat_request_replay import A, follow as follow, selected
from test_screening_mail import screening, settings  # noqa: F401

pytestmark = pytest.mark.asyncio
WRITE = "帮我写一封邮件给 author@example.test 核对交期"


@pytest.fixture
def writer(desk, monkeypatch):
    generate = AsyncMock(
        return_value=(
            dict(action="draft", to=[], subject="Delivery", body_text="OK"),
            None,
        )
    )
    monkeypatch.setattr(frontdesk, "decide", AsyncMock(return_value=("mail", "")))
    monkeypatch.setattr(desk.chat.mail, "_generate", generate)
    return generate


async def interrupted(desk, monkeypatch, message=WRITE, **kwargs):
    chat = desk.chat
    save = chat._save_state

    def crash(state):
        if state["messages"][-1]["role"] == "assistant":
            raise TimeoutError("lost conversation write")
        save(state)

    with monkeypatch.context() as patch:
        patch.setattr(chat, "_save_state", crash)
        with pytest.raises(TimeoutError):
            await chat.send(message, run_id=A, **kwargs)
    assert len(desk.outbox.list()) == 1
    return ScreeningChat(
        chat.service,
        chat.mail,
        chat.projects,
        personal=chat.personal,
        mailbox=chat.mailbox,
    )


async def test_compose_after_user_commit_repairs_only_reply_once(
    desk, writer, monkeypatch
):
    chat = await interrupted(desk, monkeypatch)
    (user,) = chat.history()
    (draft,) = desk.outbox.list()
    edited = desk.outbox.update(
        draft["id"], draft["revision"], draft["to"], draft["subject"], "User edit"
    )
    result = await chat.send(WRITE, run_id=A)
    assert result["replayed"] and result["outbox"] == edited
    saved, reply = result["messages"]
    assert saved == user and reply["run_id"] == A
    assert reply["outbox_id"] == chat.snapshot()["outbox_id"] == edited["id"]
    assert reply["action_receipts"] == [
        dict(action="draft", status="completed", receipt_ref=edited["id"])
    ]
    assert (await chat.send(WRITE, run_id=A))["messages"] == [saved, reply]
    with pytest.raises(ScreeningError, match="mail_selection_changed"):
        await chat.send(WRITE + " 改到周五", run_id=A)
    assert writer.await_count == len(desk.outbox.list()) == 1


async def test_followup_after_insert_repairs_both_messages_once(
    desk, follow, monkeypatch
):
    context, review = follow
    question = "帮我起草跟进邮件"
    chat = await interrupted(desk, monkeypatch, question, context=context)
    assert not chat.history()
    result = await chat.send(question, context, run_id=A)
    assert result["frontdesk"] == "followup"
    user, reply = result["messages"]
    assert (
        user["content"] == question and user["project_query"] and reply["project_query"]
    )
    assert reply["action_receipts"][0]["receipt_ref"] == result["outbox"]["id"]
    await chat.send(question, context, run_id=A)
    assert len(chat.history()) == 2 and review.await_count == 1


async def test_direct_reply_missing_result_has_no_report_or_safe_retry(
    desk, monkeypatch
):
    save = AsyncMock(return_value=None)
    monkeypatch.setattr(desk.outbox, "from_original", save)
    choice = MailSelection(origin="mailbox", ids=[FIRST], action="reply")
    result = await desk.chat.send("回复", selection_request=choice)
    message = result["messages"][-1]
    assert not message.get("goal_report")
    assert (
        "草稿保存结果未知" in message["content"] and "勿重复创建" in message["content"]
    )
    assert not result["outbox"] and not desk.outbox.list()
    save.assert_awaited_once()


async def test_direct_reply_without_plan_rechecks_original(desk, monkeypatch):
    choice = MailSelection(origin="mailbox", ids=[FIRST], request_id=A, action="reply")
    chat = await interrupted(desk, monkeypatch, "回复", selection_request=choice)
    original = desk.raw[FIRST]
    desk.raw[FIRST] += b"changed"
    with pytest.raises(ScreeningError, match="mail_selection_changed"):
        await chat.send("回复", selection_request=choice)
    assert not chat.history()
    desk.raw[FIRST] = original
    result = await chat.send("回复", selection_request=choice)
    assert result["frontdesk"] == "selected_mail"
    user, reply = result["messages"]
    assert user["mail_scope"] == reply["mail_scope"] == choice.scope
    assert reply["outbox_id"] == result["outbox"]["id"]
    assert len(desk.outbox.list()) == 1 and not desk.requests


async def test_recover_selected_does_not_overwrite_a_concurrent_turn(desk, monkeypatch):
    chat = await interrupted(desk, monkeypatch, REQUEST, selection_request=selected())
    read = chat.mailbox.original

    async def read_and_advance(key):
        await desk.chat.send("你好")
        return await read(key)

    monkeypatch.setattr(chat.mailbox, "original", read_and_advance)
    result = await chat.send(REQUEST, selection_request=selected())
    assert result["replayed"] and len(result["messages"]) == 2
    assert result["messages"][0]["content"] == "你好"
    assert not result["messages"][-1].get("steps")


async def test_cleared_chat_does_not_resurrect_interrupted_turn(
    desk, writer, monkeypatch
):
    chat = await interrupted(desk, monkeypatch)
    thread = chat.snapshot()["conversation"]["id"]
    chat.manage(ConversationAction(action="clear", current=thread))
    result = await chat.send(WRITE, run_id=A)
    assert result["replayed"] and not result["messages"]
    assert len(chat.conversations.current()["messages"]) == 1
    assert writer.await_count == len(desk.outbox.list()) == 1


async def test_same_request_id_in_different_threads_never_reuses_draft(desk, writer):
    chat = desk.chat
    original = await chat.send(WRITE, run_id=A)
    thread = chat.snapshot()["conversation"]["id"]
    current = chat.manage(ConversationAction(action="new", current=thread))
    second = await chat.send(WRITE, run_id=A)
    assert original["outbox"]["id"] != second["outbox"]["id"]
    chat.manage(
        ConversationAction(
            action="open", current=current["conversation"]["id"], target=thread
        )
    )
    replay = await chat.send(WRITE, run_id=A)
    assert replay["messages"] == original["messages"]
    assert replay["outbox"] == original["outbox"]
    assert writer.await_count == len(desk.outbox.list()) == 2


async def test_no_regeneration_when_receipted_row_is_unavailable(
    desk, writer, monkeypatch
):
    result = await desk.chat.send(WRITE, run_id=A)
    store = desk.chat.service.store
    monkeypatch.setattr(store, "outbox_get", lambda _: None)
    with pytest.raises(MailOutboxError, match="mail_outbox_record_not_found"):
        await desk.chat.send(WRITE, run_id=A)
    assert writer.await_count == len(desk.outbox.list()) == 1
    assert desk.chat.history() == result["messages"]


@pytest.mark.parametrize("status", ["sent", "unknown"])
async def test_repair_returns_live_status_without_reporting_new_draft(
    desk, writer, monkeypatch, status
):
    chat = await interrupted(desk, monkeypatch)
    (record,) = chat.service.store.outbox_all()
    record["status"] = record["items"][0]["status"] = status
    chat.service.store.outbox_save(record)
    result = await chat.send(WRITE, run_id=A)
    assert result["outbox"]["status"] == status and result["replayed"]
    reply = result["messages"][-1]
    assert "本次未重复创建草稿或发送" in reply["content"]
    assert reply["outbox_id"] == record["id"] and not reply.get("action_receipts")
    assert writer.await_count == len(desk.outbox.list()) == 1
