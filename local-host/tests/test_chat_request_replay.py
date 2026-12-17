"""No network: real encrypted local drafts and in-process review cancellation."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from local_host import frontdesk, screening_routes, workday
from local_host.mail_actions import apply_steps
from local_host.resume_screening import ScreeningError
from local_host.screening_chat import ScreeningChat
from local_host.selected_mail import MailSelection
from test_assist_recovery import FIRST, SECOND, REQUEST, desk as desk
from test_screening_mail import screening, settings  # noqa: F401

pytestmark = pytest.mark.asyncio
A, B = "a" * 32, "b" * 32


def selected(key=A, ids=None):
    return MailSelection(origin="mailbox", ids=ids or [FIRST, SECOND], request_id=key)


async def test_selected_replay_after_other_turn_preserves_edited_version(desk):
    first = await desk.chat.send(REQUEST, selection_request=selected())
    draft = first["outbox"]
    edited = desk.outbox.update(
        draft["id"], draft["revision"], draft["to"], draft["subject"], "Keep my changes"
    )
    await desk.chat.send(
        "核实第二封后再写一份回复并建待办", selection_request=selected(B)
    )
    repeated = await desk.chat.send(REQUEST, selection_request=selected())
    assert repeated["replayed"] and repeated["outbox"] == edited
    assert len(desk.requests) == len(desk.outbox.list()) == 2
    assert len(desk.chat.history()) == 4
    for message, choice in (
        ("按第二封建待办并转发", selected()),
        (REQUEST, selected(ids=[SECOND, FIRST])),
    ):
        with pytest.raises(ScreeningError, match="mail_selection_changed"):
            await desk.chat.send(message, selection_request=choice)
    assert len(desk.requests) == len(desk.outbox.list()) == 2


async def test_unknown_draft_is_not_retried_after_unrelated_request(desk, monkeypatch):
    save = desk.outbox.from_original
    monkeypatch.setattr(
        desk.outbox, "from_original", AsyncMock(side_effect=TimeoutError)
    )
    first = await desk.chat.send(REQUEST, selection_request=selected())
    assert first["messages"][-1]["goal_report"]["reconcile"] == ["reply"]
    monkeypatch.setattr(desk.outbox, "from_original", save)
    await desk.chat.send("请核对第二封，建待办并回复", selection_request=selected(B))
    replay = await desk.chat.send(REQUEST, selection_request=selected())
    assert replay["messages"][-1]["goal_report"]["reconcile"] == ["reply"]
    assert not replay["outbox"] and len(desk.outbox.list()) == 1
    assert len(desk.requests) == 2


async def test_lost_conversation_commit_recovers_plan_without_second_generation(
    desk, monkeypatch
):
    def fail(_state):
        raise TimeoutError("simulated conversation checkpoint interruption")

    monkeypatch.setattr(desk.chat, "_save_state", fail)
    with pytest.raises(TimeoutError):
        await desk.chat.send(REQUEST, selection_request=selected())
    assert not desk.chat.history() and len(desk.outbox.list()) == 1
    old = desk.chat
    chat = ScreeningChat(
        old.service, old.mail, old.projects, personal=old.personal, mailbox=old.mailbox
    )
    response = await chat.send(REQUEST, selection_request=selected())
    assert response["replayed"] and response["outbox"] == desk.outbox.list()[0]
    message = response["messages"][-1]
    receipts = message["goal_report"]["receipts"]
    assert receipts["task"]["status"] == "needs_confirmation"
    assert receipts["reply"]["receipt_ref"] == response["outbox"]["id"]
    assert len(message["steps"]) == 1 and message["steps"][0]["ref"]["uid"] == 2
    apply_steps(chat, message["id"], False)
    await chat.send(REQUEST, selection_request=selected())
    assert len(desk.requests) == len(desk.outbox.list()) == 1
    assert (
        len(chat.history()) == 2
        and len(desk.tracker.current()[1]["report"]["groups"][0]["tasks"]) == 1
    )


async def test_same_key_different_accounts_never_reuses_a_draft(desk):
    store = desk.chat.service.store
    previous = store.config("account")
    first = await desk.chat.send(REQUEST, selection_request=selected())
    other = dict(previous, email_address="other@example.test", credential_ref="second")
    store.set_config("account", other)
    desk.chat.mailbox.account = other
    second = await desk.chat.send(REQUEST, selection_request=selected())
    assert second["outbox"]["sender"] == "other@example.test"
    assert second["outbox"]["id"] != first["outbox"]["id"]
    assert len(store.outbox_all()) == 2 and len(desk.outbox.list()) == 1
    store.set_config("account", previous)
    desk.chat.mailbox.account = previous
    again = await desk.chat.send(REQUEST, selection_request=selected())
    assert again["replayed"] and again["outbox"] == first["outbox"]


@pytest.fixture
def follow(desk, monkeypatch):
    context = dict(scope="scope", group="one")
    group = dict(name="Delivery", id="one")
    draft = dict(
        to=["author2@example.test"], subject="Verify", body_text="Please confirm."
    )
    review = AsyncMock(return_value=("请核对。", draft, []))
    monkeypatch.setattr(frontdesk, "decide", AsyncMock(return_value=("followup", "")))
    monkeypatch.setattr(workday, "selection", lambda *_: (group, None))
    monkeypatch.setattr(workday, "review", review)
    monkeypatch.setattr(desk.chat.personal, "observe", lambda *args: None)
    return context, review


async def test_project_followup_replay_after_lost_insert_ack(desk, follow, monkeypatch):
    context, review = follow
    insert = desk.chat.service.store.outbox_insert

    def lost_ack(record):
        assert insert(record)
        raise TimeoutError()

    monkeypatch.setattr(desk.chat.service.store, "outbox_insert", lost_ack)
    response = await desk.chat.send("帮我起草跟进邮件", context, run_id=A)
    replayed = await desk.chat.send("帮我起草跟进邮件", context, run_id=A)
    assert response["outbox"] == replayed["outbox"] == desk.outbox.list()[0]
    with pytest.raises(ScreeningError, match="mail_selection_changed"):
        await desk.chat.send("帮我起草跟进邮件", dict(context, group="two"), run_id=A)
    assert review.await_count == len(desk.outbox.list()) == 1


async def test_cancel_while_project_writer_is_running_has_no_late_write(
    desk, follow, monkeypatch
):
    context, review = follow
    started = asyncio.Event()

    async def slow_writer(*args):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            # A provider which finished while cancellation was in flight.
            return review.return_value

    review.side_effect = slow_writer
    monkeypatch.setattr(screening_routes, "ScreeningChat", lambda *a, **kw: desk.chat)
    router = screening_routes.build_screening_routes(desk.chat.service, desk.outbox)
    control = next(
        r.endpoint for r in router.routes if getattr(r, "name", None) == "review_status"
    )
    running = asyncio.create_task(desk.chat.send("帮我起草跟进邮件", context, run_id=A))
    await asyncio.wait_for(started.wait(), 3)
    assert not (await control(B, "cancel"))["running"]
    assert (await control(A, "status"))["running"]
    assert (await control(A, "cancel"))["running"]
    response = await running
    assert (
        response["frontdesk"] == "cancelled"
        and not (await control(A, "status"))["running"]
    )
    assert not desk.outbox.list() and not desk.chat.history()
