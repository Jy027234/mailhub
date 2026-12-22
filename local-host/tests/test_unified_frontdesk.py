"""Default E7 entry with a real tool loop and offline gateway."""

import pytest

pytest.importorskip("agentctl.embed.harness")
from agentctl.sdk.types import LLMResponse
from local_host import ai
from local_host.conversations import ConversationAction
from test_native_frontdesk import native as native, call, desk, screening, settings  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture
def unified(native, monkeypatch):
    monkeypatch.delenv("MAILHUB_FRONTDESK_ENGINE")
    if not ai.e7_default():
        pytest.skip("requires E7")
    chat, *_ = native
    assert chat._load_state()["frontdesk_engine"] == "e7"
    return native


async def test_default_route_and_reopen(unified):
    chat, replies, wire, _ = unified
    text = "打开项目参考，我要查知识库"
    replies.append(call("workspace", route="references", request_quote=text))
    reply = await chat.send(text)
    assert reply["assist"]["engine"] == "native"
    assert "已打开项目参考" in reply["messages"][-1]["content"], (
        reply["messages"][-1]["content"],
        reply["assist"],
    )
    assert len(wire) == 1
    names = {row["function"]["name"] for row in wire[0]["tools"]}
    assert {
        "mailhub_project_priority",
        "mailhub_workspace",
        "mailhub_search",
        "mailhub_mail_plan",
        "mailhub_remember",
    } <= names
    old = chat._load_state()["thread_id"]
    new = chat.manage(ConversationAction(action="new", current=old))["conversation"]
    chat.manage(ConversationAction(action="open", current=new["id"], target=old))
    replies.extend([call("search", query="验收"), LLMResponse("验收 [1]")])
    result = await chat.send("查验收邮件")
    assert (
        result["assist"]["engine"] == "native"
        and result["messages"][-1]["mail_sources"]
    )


@pytest.mark.parametrize("first", ["read", "quoted", "invented"])
async def test_reference_cannot_grant_handoff(unified, first):
    chat, replies, _, _ = unified
    if first == "read":
        replies.append(call("search", query="验收"))
    replies.append(call("workspace", route="learn_style", request_quote="学习写作风格"))
    text = {
        "read": "查验收，说明如何学习写作风格",
        "quoted": "解释“学习写作风格”",
        "invented": "我现在关注哪个项目？",
    }[first]
    reply = await chat.send(text)
    assert reply["assist"]["status"] == "blocked"
    assert not chat.personal.state()["version"]


async def test_legacy_thread_keeps_engine(unified, monkeypatch):
    chat, *_ = unified
    state = chat._load_state()
    state.pop("frontdesk_engine")
    state["messages"] = [chat._new_message("user", "历史问题")]
    chat._save_state(state)
    assert not ai.native_enabled(chat._load_state())
    new = chat.manage(ConversationAction(action="new", current=state["thread_id"]))[
        "conversation"
    ]
    assert ai.native_enabled(chat._load_state())
    chat.manage(
        ConversationAction(action="open", current=new["id"], target=state["thread_id"])
    )
    assert not ai.native_enabled(chat._load_state())


@pytest.mark.parametrize("requested", ["task", "forward"])
async def test_objectives_are_fixed_before_mail_content(
    unified, monkeypatch, requested
):
    from unittest.mock import AsyncMock

    chat, replies, _, _ = unified
    review = AsyncMock(return_value={"frontdesk": "selected_mail"})
    monkeypatch.setattr(chat, "_review_selected", review)
    text = "查验收邮件，按第1封建待办"
    replies.extend(
        [
            call("search", query="验收", objectives=["task"]),
            call("mail_plan", numbers=[1], objectives=[requested], request_quote=text),
        ]
    )
    result = await chat.send(text)
    if requested == "task":
        review.assert_awaited_once()
        assert review.await_args.args[-1] == ["task"]
        assert review.await_args.args[1].ids == list(chat.mailbox.sources)
    else:
        review.assert_not_awaited()
        assert result["assist"]["status"] == "blocked"


async def test_unused_older_tab_and_emergency_default(unified, monkeypatch):
    chat, *_ = unified
    blank = chat._load_state()
    blank.pop("frontdesk_engine")
    chat._save_state(blank)
    assert ai.native_enabled(chat._load_state())
    chat._save_state(chat._load_state())
    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "legacy")
    assert ai.native_enabled(chat._load_state())
    chat.manage(ConversationAction(action="new", current=blank["thread_id"]))
    assert not ai.native_enabled(chat._load_state())
