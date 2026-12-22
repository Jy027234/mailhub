"""Test real workbench + SDK on controlled SSE faults. No live endpoints."""

import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("agentctl.embed.harness")
from local_host import mail_chat, native_frontdesk as host
from local_host.screening_chat import ScreeningChatError
from test_native_gateway import _event
from test_native_read_recovery import (
    TURN,
    call,
    desk as desk,
    settings as settings,
    screening as screening,
    project as project,
    pause,
    reopen,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not hasattr(host.harness, "failed_no_effect"), reason="E6 SDK only"
    ),
]


@pytest.fixture(autouse=True)
def trial(monkeypatch):
    for name in ("TEXT_DRAFT", "VERBATIM", "E5", "E6"):
        monkeypatch.setenv("MAILHUB_TRIAL_" + name, "1")


PART = _event({"content": "未核对的片段"})
DONE = b"data: [DONE]\n\n"
FINISH = _event({}, "stop")
TEXT = "给 owner@example.test 写一封说明明天开会的通知"
DRAFT = call(
    "mailhub_draft",
    request_quote=TEXT,
    draft_intent="new",
    recipient="owner@example.test",
)


@pytest.mark.parametrize("cut", [PART, PART + FINISH, b""])
async def test_explicit_resume_after_restart(project, cut):
    chat, _, _, wire, replies = project
    replies[1] = cut
    control = await pause(chat)
    assert "未核对的片段" not in str(chat.history())
    chat = reopen(chat)
    result = await chat.resume_read(**control)
    assert result["messages"][-1]["run_id"] == TURN
    assert result["messages"][-1]["content"] == "已核对 [1]"
    assert result["messages"][-1]["mail_sources"][0]["number"] == 1
    assert not chat.mail.outbox.list()
    with pytest.raises(ScreeningChatError):
        await chat.resume_read(**control)
    assert len(wire) == 3
    assert wire[1]["messages"][-1] == wire[2]["messages"][-1]
    assert not {"mailhub_draft", "mailhub_remember"} & {
        t["function"]["name"] for t in wire[2]["tools"]
    }


async def test_resume_view_preserves_match_and_source_positions():
    detail = dict(
        name="Alpha",
        filtered=False,
        tasks=[{"text": "复核"}],
        evidence=[{"number": 7, "date": "2026-12-05"}, {"partial": True}],
        pending_digest=["复核"],
        pending_truncated=False,
        open_tasks=1,
        status="待确认",
    )
    matched = dict(detail, name="Beta", filtered=True)
    page = dict(results=[detail, matched], matched=5, has_more=True, next_offset=2)
    project_view = host.resume_project_view
    assert project_view("mailhub_original", {}, page) is None
    assert project_view("mailhub_project", {"query": ""}, page) is None
    reduced = project_view("mailhub_project", {"query": "复核"}, deepcopy(page))
    first, second = reduced["results"]
    assert second == matched
    assert first == {
        k: v
        for k, v in detail.items()
        if k not in {"tasks", "pending_digest", "pending_truncated"}
    }
    assert dict(reduced, results=[]) == dict(page, results=[])


@pytest.mark.skipif(
    "resume_projection" not in host.NativeHarness.__dataclass_fields__,
    reason="requires resumable views",
)
async def test_resume_can_expand_original_tasks(project, monkeypatch):
    monkeypatch.setenv("MAILHUB_TRIAL_E7", "1")
    chat, _, group, wire, replies = project
    group["tasks"] = [
        dict(text=f"核查明细第 {i} 项", done=False, due="", estimated=False)
        for i in range(12)
    ]
    replies[1] = PART
    control = await pause(chat)
    before = json.loads(wire[1]["messages"][-1]["content"])
    assert before["output"]["results"][0]["tasks"]
    replies.insert(
        0, call("read_tool_result", ref=before["ref"], path="/results/0/tasks")
    )
    result = await reopen(chat).resume_read(**control)
    resumed = json.loads(wire[2]["messages"][-1]["content"])
    assert resumed["ref"] == before["ref"]
    row = resumed["output"]["results"][0]
    assert "tasks" not in row and row["open_tasks"] == 12
    assert row["evidence"] == before["output"]["results"][0]["evidence"]
    assert all(
        task["text"] in wire[3]["messages"][-1]["content"] for task in group["tasks"]
    )
    assert result["messages"][-1]["mail_sources"][0]["number"] == 1
    assert result["assist"]["status"] == "completed" and not chat.mail.outbox.list()


@pytest.mark.parametrize("case", ["revision", "scope", "version", "changed_user"])
async def test_changed_binding(project, case):
    chat, _, group, wire, replies = project
    replies[1] = PART
    control = await pause(chat)
    if case == "revision":
        control["revision"] += 1
    elif case == "scope":
        chat.service.store.set_config("account", {})
    elif case == "version":
        group["status"] = "新资料"
    else:
        control["conversation_id"] = "e" * 32
    with pytest.raises(ScreeningChatError):
        await reopen(chat).resume_read(**control)
    assert len(wire) == 2


@pytest.mark.parametrize(
    "damaged",
    [
        PART + DONE,
        PART + FINISH + b"data: [DO",
        b"data: {bad}\n\n",
        PART + FINISH + PART + DONE,
        PART + _event({}, "unknown") + DONE,
        _event(
            {
                "tool_calls": [
                    dict(
                        index=0,
                        id="x",
                        function={"name": "mailhub_draft", "arguments": "{"},
                    )
                ]
            },
            "tool_calls",
        )
        + DONE,
        _event(
            {
                "tool_calls": [
                    dict(
                        index=0,
                        id="x",
                        function={"name": "mailhub_draft", "arguments": "{"},
                    )
                ]
            },
            "tool_calls",
        ),
        _event({"tool_calls": {}}) + FINISH + DONE,
        _event({}, "tool_calls"),
        PART + _event({}, "length"),
    ],
)
async def test_broken_never_resumed(project, damaged):
    chat, _, _, wire, replies = project
    replies[1] = damaged
    result = await chat.send("只查 ABC，注明原件", run_id=TURN)
    assert result["assist"]["stop_reason"] == "model_gateway_invalid_response"
    assert "read_resume" not in chat.history()[-1]
    assert len(wire) == 2 and not chat.mail.outbox.list()


@pytest.mark.parametrize("saved", [False, True])
async def test_draft_cut_no_replay(project, monkeypatch, saved):
    chat, _, _, wire, replies = project
    writer = AsyncMock(
        return_value=dict(
            action="draft", subject="例会", body_text="请参加明天的例会。"
        )
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    tool = dict(DRAFT["tool_calls"][0], index=0)
    replies[:] = (
        [DRAFT, PART] if saved else [_event({"tool_calls": [tool]}, "tool_calls")]
    )
    result = await chat.send(TEXT, run_id=TURN)
    assert result["assist"]["status"] == "paused"
    assert "read_resume" not in chat.history()[-1]
    assert "未核对的片段" not in str(result)
    if saved:
        assert result["outbox"]["requires_review"]
        assert (await chat.send(TEXT, run_id=TURN))["replayed"]
    assert len(wire) == 1 + int(saved)
    assert len(chat.mail.outbox.list()) == writer.await_count == int(saved)
