"""Native read continuation through the real chat owner and a synthetic HTTP transport."""

from dataclasses import replace
import json

import httpx
import pytest

pytest.importorskip("agentctl.embed.harness")
from local_host import native_frontdesk as host
from local_host.conversations import ConversationAction, ConversationError
from local_host.resume_screening import ScreeningError
from local_host.screening_chat import ScreeningChat, ScreeningChatError
from local_host.screening_routes import ResumeReadBody
from local_host.selected_mail import MailSelection, single
from local_host.workspace_assist import source_binding
from test_workspace_assist import desk as desk, screening, settings  # noqa: F401

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        "projection" not in host.NativeHarness.__dataclass_fields__,
        reason="requires versioned native reads",
    ),
]
TURN, CONTROL = "a" * 32, "b" * 32


def call(name, **args):
    return dict(
        role="assistant",
        content="",
        tool_calls=[
            dict(
                id="call_" + name,
                type="function",
                function=dict(name=name, arguments=json.dumps(args)),
            )
        ],
    )


@pytest.fixture
def project(desk, monkeypatch):
    chat, _, key = desk
    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "native")
    group = dict(
        id="abc",
        name="试点 · ABC 申请",
        status="核对",
        tasks=[],
        sources=[
            dict(
                id="s",
                subject="交期核查",
                quote="请于17号确认" * 24,
                progress="核对",
                at="2026-12-10",
            )
        ],
    )
    tracker = dict(
        report=dict(groups=[group]),
        sources={"s": dict(folder="INBOX", validity="23", uid=1)},
    )
    monkeypatch.setattr(chat.personal, "groups", lambda: [group])
    monkeypatch.setattr(
        chat.personal.tracker,
        "current",
        lambda: (chat.service.store.config("account"), tracker),
    )
    gateway = host.NativeGateway
    wire = []
    replies = [
        call("mailhub_project", query="ABC"),
        httpx.ReadTimeout("synthetic"),
        "已核对 [1]",
    ]

    async def post(request):
        wire.append(json.loads(request.content))
        item = replies.pop(0)
        if callable(item):
            item = await item()
        if isinstance(item, Exception):
            raise item
        if isinstance(item, bytes):
            return httpx.Response(
                200, content=item, headers={"content-type": "text/event-stream"}
            )
        msg = item if isinstance(item, dict) else dict(role="assistant", content=item)
        return httpx.Response(
            200,
            json={
                "choices": [
                    dict(
                        message=msg,
                        finish_reason="tool_calls" if msg.get("tool_calls") else "stop",
                    )
                ]
            },
        )

    monkeypatch.setattr(
        host,
        "NativeGateway",
        lambda cfg, **kw: gateway(cfg, transport=httpx.MockTransport(post), **kw),
    )
    return chat, key, group, wire, replies


async def pause(chat):
    result = await chat.send("请只查 ABC 项目并附上原件编号。", run_id=TURN)
    assert result["assist"]["status"] == "paused"
    assert result["frontdesk"] == "blocked" and not result["messages"][-1].get(
        "mail_sources"
    )
    snapshot = chat.snapshot()
    assert snapshot["messages"] == result["messages"]
    resume = snapshot["messages"][-1]["read_resume"]
    assert set(resume) == {"revision", "expires_at"}
    return ResumeReadBody(
        control="resume",
        conversation_id=snapshot["conversation"]["id"],
        run_id=TURN,
        request_id=CONTROL,
        revision=resume["revision"],
    ).model_dump()


def reopen(chat):
    return ScreeningChat(
        chat.service,
        chat.mail,
        projects=chat.projects,
        personal=chat.personal,
        mailbox=chat.mailbox,
    )


async def test_explicit_read_recovery(project):
    chat, key, _, wire, replies = project
    control = await pause(chat)
    original = chat.history()
    assert len(wire) == 2
    ref = json.loads(wire[1]["messages"][-1]["content"])["ref"]
    replies.insert(0, call("read_tool_result", ref=ref, path="/results/0/evidence"))
    chat = reopen(chat)
    result = await chat.resume_read(**control)
    assert result["messages"] == chat.history() == chat.snapshot()["messages"]
    user, reply = result["messages"][-2:]
    assert len(result["messages"]) == len(original) and user == original[-2]
    assert reply["id"] == original[-1]["id"] and reply["run_id"] == TURN
    assert reply["content"] == "已核对 [1]" and "read_resume" not in reply
    assert result["assist"]["status"] == "completed"
    assert source_binding(chat, user, reply, chat.personal.state())
    (link,) = reply["mail_sources"]
    assert link["number"] == 1 and link["id"] == key
    assert await single(chat, MailSelection(origin=link["origin"], ids=[link["id"]]))
    chat.mailbox.original.assert_awaited_once_with(key)
    assert wire[1]["messages"][-1] == wire[2]["messages"][-1]
    assert "请于17号确认" in wire[3]["messages"][-1]["content"]
    assert not {"mailhub_draft", "mailhub_remember"} & {
        t["function"]["name"] for t in wire[2]["tools"]
    }
    saved = chat.conversations.current()
    events = saved["native_log"]["events"]
    assert [e["type"] for e in events].count("turn.resumed") == 1
    assert events[-1]["status"] == "completed" and events[-1]["turn_id"] == TURN
    assert sum(e["type"] == "tool.started" for e in events) == 1
    with pytest.raises(ScreeningChatError):
        await chat.resume_read(**control)
    assert len(wire) == 4 and saved == chat.conversations.current()
    assert not chat.mail.outbox.list()


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "new",
        "clear",
        "wrong_turn",
        "credentials",
        "source",
        "project",
        "revoked",
        "profile",
        "pending",
        "approval",
        "write",
        "revision",
        "disabled",
        "old_id",
    ],
)
async def test_denied_before_dispatch(project, monkeypatch, case):
    chat, key, group, wire, _ = project
    control = await pause(chat)
    store = chat.service.store
    if case == "expired":
        monkeypatch.setattr(host, "time", lambda: 1e12)
    elif case in {"new", "clear"}:
        chat.manage(ConversationAction(action=case, current=control["conversation_id"]))
    elif case == "wrong_turn":
        control["run_id"] = "c" * 32
    elif case == "credentials":
        store.set_config(
            "account", dict(store.config("account"), credential_ref="other-test-only")
        )
    elif case == "source":
        chat.mailbox.sources.pop(key)
    elif case == "project":
        group["status"] = "已更新"
    elif case == "revoked":
        make = host.WorkspacePorts.ports

        def revoked(self):
            self.scopes.remove("workspace.read")
            return make(self)

        monkeypatch.setattr(host.WorkspacePorts, "ports", revoked)
    elif case == "profile":
        chat.service.settings = replace(
            chat.service.settings, ai_gateway_model="different-model"
        )
    elif case in {"pending", "approval", "write"}:
        state = chat.conversations.current()
        event = next(
            e for e in state["native_log"]["events"] if e["type"] == "tool.completed"
        )
        event.update(
            dict(
                pending=dict(
                    type="tool.started", status="unknown", action_id="pending"
                ),
                approval=dict(
                    type="approval.requested",
                    status="waiting_approval",
                    approval_id="a",
                ),
                write=dict(
                    capability_id="mailhub_draft", action_id="done", receipt="draft"
                ),
            )[case]
        )
        store.set_config(chat.conversations.key(), state)
    elif case == "disabled":
        monkeypatch.delenv("MAILHUB_FRONTDESK_ENGINE")
    elif case == "revision":
        control["revision"] += 1
    elif case == "old_id":
        control["request_id"] = TURN
    before = store.configs_with_prefix("resume_screening_chat")
    with pytest.raises((ScreeningChatError, ScreeningError, ConversationError)):
        await chat.resume_read(**control)
    assert len(wire) == 2 and not chat.mail.outbox.list()
    assert store.configs_with_prefix("resume_screening_chat") == before


@pytest.mark.parametrize("case", ["version", "bad_number", "timeout", "concurrent"])
async def test_failed_resume_never_replaces_reply(project, case):
    chat, _, group, wire, replies = project
    control = await pause(chat)
    initial = chat.conversations.current()

    async def interrupted():
        if case == "version":
            group["status"] = "已更新"
        elif case == "concurrent":
            reopen(chat).manage(
                ConversationAction(
                    action="rename",
                    current=control["conversation_id"],
                    target=control["conversation_id"],
                    title="另一窗口",
                )
            )
        elif case == "bad_number":
            return "已核对 [8]"
        elif case == "timeout":
            return httpx.ReadTimeout("synthetic")
        return "已核对 [1]"

    replies[0] = interrupted
    if case == "bad_number":
        replies.append(
            "已核对 [8]"
        )  # Repeating an invalid reference cannot pass review.
    with pytest.raises((ScreeningChatError, ConversationError, host.GatewayError)):
        await chat.resume_read(**control)
    saved = chat.conversations.current()
    assert saved["messages"] == initial["messages"]
    assert saved["native_log"]["events"] == initial["native_log"]["events"]
    if case == "concurrent":
        assert saved["title"] == "另一窗口"
    assert "read_resume" not in chat.history()[-1]
    with pytest.raises(ScreeningChatError):
        await reopen(chat).resume_read(**control)
    assert len(wire) == 3 + int(case == "bad_number") and not chat.mail.outbox.list()


async def test_second_window_cannot_dispatch(project):
    chat, _, _, wire, replies = project
    control = await pause(chat)

    async def compete():
        with pytest.raises(ScreeningChatError):
            await reopen(chat).resume_read(**dict(control, request_id="d" * 32))
        return "已核对 [1]"

    replies[0] = compete
    assert (await chat.resume_read(**control))["assist"]["status"] == "completed"
    assert len(wire) == 3


async def test_text_is_a_new_turn(project):
    chat, _, _, wire, replies = project
    await pause(chat)
    replies.append("请重新查询原件。")
    assert (await chat.send("继续", run_id=CONTROL))["assist"]["status"] == "completed"
    events = chat.conversations.current()["native_log"]["events"]
    assert events[-1]["turn_id"] == CONTROL and len(wire) == 4
    assert "[1]" not in chat.history()[-1]["content"]
    assert all(e["type"] != "turn.resumed" for e in events)
    assert not any("read_resume" in message for message in chat.history())


@pytest.mark.parametrize(
    "args",
    [
        ("mailhub_search", {"query": "验收"}),
        ("mailhub_project", {"query": "ABC", "draft_intent": "new"}),
    ],
)
async def test_unversioned_or_draft_never_offered(project, args):
    chat, _, _, wire, replies = project
    replies[0] = call(args[0], **args[1])
    result = await chat.send("请查 ABC 项目", run_id=TURN)
    assert len(wire) == 2 and "read_resume" not in result["messages"][-1]
    assert "read_resume" not in chat.conversations.current()["native_log"]


async def test_control_requires_session_and_exact_body(project, monkeypatch):
    from time import time
    from fastapi import FastAPI
    from local_host import screening_routes as api

    chat, _, _, wire, _ = project
    monkeypatch.setattr(api, "ScreeningChat", lambda *args, **kw: chat)
    app = FastAPI()
    app.include_router(
        api.build_screening_routes(
            chat.service, chat.mail.outbox, personal=chat.personal
        )
    )
    url = "http://127.0.0.1:8090"
    endpoint = "/api/resume-screening/chat"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=url, headers={"Origin": url}
    ) as client:
        control = await pause(chat)
        assert (await client.post(endpoint, json=control)).status_code == 401
        client.cookies.set(
            api.COOKIE,
            api.sign_token(
                chat.service.settings.service_token, "session", int(time()) + 60
            ),
        )
        assert (
            await client.post(endpoint, json=dict(control, message="继续"))
        ).status_code == 422
        assert (
            await client.post(endpoint, json=dict(control, revision=True))
        ).status_code == 422
        assert len(wire) == 2
        answer = await client.post(endpoint, json=control)
        assert answer.status_code == 200 and answer.json()["messages"] == chat.history()
        assert (await client.post(endpoint, json=control)).status_code == 409
        assert len(wire) == 3


async def test_overview_without_original_can_resume_but_cannot_invent_numbers(project):
    chat, _, _, wire, replies = project
    replies[0] = call("mailhub_project", query="")
    replies[2] = "总览显示一个项目。"
    control = await pause(chat)
    result = await chat.resume_read(**control)
    assert len(wire) == 3 and result["assist"]["status"] == "completed"
    assert "mail_sources" not in result["messages"][-1]
