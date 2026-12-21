import json
import time

import httpx
import pytest
from fastapi import FastAPI

from local_host import frontdesk, plan_check
from local_host.ai import _ModelReply
from local_host.mail_actions import apply_steps
from local_host.screening_routes import COOKIE, build_screening_routes, sign_token
from test_assist_recovery import desk, screening, settings  # noqa: F401

RID = "e" * 32


def scripted(monkeypatch, *answers):
    calls = []

    async def complete(**kw):
        assert "batch 2" not in kw["user_prompt"]
        data = json.loads(kw["user_prompt"])
        calls.append(data["context_summary"]["task_progress"])
        goal = answers[len(calls) - 1]
        choice = (
            dict(
                mode="clarify",
                message="先核对哪项？",
                clarification_decision={"questions": [{"question": "先核对哪项？"}]},
            )
            if not goal
            else dict(
                mode="delegate",
                message="核对回执",
                proposed_invocations=[
                    dict(capability_id="mailhub.verify_plan", arguments={"goal": goal})
                ],
            )
        )
        return _ModelReply(json.dumps(choice), "stop")

    monkeypatch.setattr(frontdesk, "_request_chat_model", complete)
    return calls


async def test_http_plan_check_and_lost_ack(desk, monkeypatch):  # noqa: F811
    entry = (await desk.send())["messages"][-1]
    chat = desk.chat
    app = FastAPI()
    app.include_router(
        build_screening_routes(
            chat.service,
            desk.outbox,
            projects=chat.projects,
            personal=chat.personal,
        )
    )
    calls = scripted(monkeypatch, "reply", "task")
    base = "http://127.0.0.1"
    url = f"/api/resume-screening/chat/plan/{entry['id']}/verify"
    body = dict(request_id=RID, operation="start", text="先核对回复草稿，再查待办")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=base,
        headers={"origin": base},
    ) as client:
        assert (await client.post(url, json=body)).status_code in (401, 403)
        client.cookies.set(
            COOKIE,
            sign_token(
                chat.service.settings.service_token, "session", int(time.time()) + 60
            ),
        )
        pending = (await client.post(url, json=body)).json()
        assert pending["status"] == "needs_confirmation", pending
        assert list(pending["receipts"]) == ["reply"]
        assert (await client.post(url, json=body)).json() == pending
        assert not desk.tracker.current()[1]
        assert len(calls) == 2
        # Commit in the real host, then lose the response at the caller.
        write = chat.service.store.update_configs

        def timeout(changes):
            write(changes)
            raise TimeoutError

        with monkeypatch.context() as m:
            m.setattr(chat.service.store, "update_configs", timeout)
            with pytest.raises(TimeoutError):
                apply_steps(chat, entry["id"], False)
        resume = dict(request_id=RID, operation="resume", revision=pending["revision"])
        result = (await client.post(url, json=resume)).json()
        assert result["status"] == "completed", result
        assert set(result["receipts"]) == {"task", "reply"}
        assert (
            result["stage_id"] == pending["stage_id"]
            and result["model_calls"] == len(calls) == 2
        )
        assert (await client.post(url, json=resume)).status_code == 409
        assert (
            len(desk.outbox.list())
            == len(desk.tracker.current()[1]["report"]["groups"][0]["tasks"])
            == 1
        )


async def test_steer_and_dismiss(desk, monkeypatch):  # noqa: F811
    entry = (await desk.send())["messages"][-1]
    calls = scripted(monkeypatch, None, "task")
    args = desk.chat, entry["id"], RID
    first = await plan_check.check_plan(*args, text="帮我核对这份计划")
    assert first["status"] == "clarify", first
    next_turn = await plan_check.check_plan(
        *args, operation="steer", revision=first["revision"], text="改为先查待办"
    )
    assert calls[-1]["updates"] == ["改为先查待办"]
    assert next_turn["status"] == "needs_confirmation"
    apply_steps(desk.chat, entry["id"], True)
    result = await plan_check.check_plan(
        *args, operation="resume", revision=next_turn["revision"]
    )
    assert result["status"] == "blocked" and not result["receipts"]
    assert not desk.tracker.current()[1] and len(calls) == 2


async def test_checkpoint_bound_to_visible_plan(desk, monkeypatch):  # noqa: F811
    entry = (await desk.send())["messages"][-1]
    scripted(monkeypatch, "task")
    args = desk.chat, entry["id"], RID
    state = await plan_check.check_plan(*args, text="核查两项")
    assert state["status"] == "needs_confirmation"
    store = desk.chat.service.store
    store.set_config(
        "account", {**store.config("account"), "credential_ref": "replaced"}
    )
    with pytest.raises((LookupError, plan_check.ScreeningError)):
        await plan_check.check_plan(*args, operation="status")
    assert not desk.tracker.current()[1]
