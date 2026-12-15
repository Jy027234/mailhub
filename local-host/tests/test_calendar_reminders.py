"""Calendar alarms run independently of project tracking and task digests."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from local_host.calendar_reminders import annotate
from local_host.project_store import ProjectError
from local_host.project_tracking import ProjectTracker
from local_host.workday_automation import notify_calendar


@pytest.fixture
def workspace(monkeypatch):
    monkeypatch.setenv("MAILHUB_WECOM_TOKEN", "example")
    storage = dict(
        account=dict(
            email_address="a@test",
            credential_ref="a",
            imap_host="example",
            imap_port=993,
        )
    )
    service = SimpleNamespace(
        store=SimpleNamespace(config=storage.get, set_config=storage.__setitem__),
        model_settings=lambda _: SimpleNamespace(ai_gateway_model=""),
    )
    settings = dict(channel="wecom")
    tracker = ProjectTracker(service)
    person = SimpleNamespace(
        tracker=tracker,
        store=service.store,
        state=lambda: settings,
        key=lambda: storage["account"]["credential_ref"],
    )
    return person


DUE = datetime(2026, 12, 15, 16, 30, tzinfo=UTC)


def add(person):
    tracker = person.tracker
    tracker.event(tracker.scope(), None, "2026-12-16", "private", "00:30", False, True)
    return tracker.current()[1]["report"]["events"][-1]


def receipts(person):
    report = person.tracker.dashboard()["discovery"]
    annotate(person, report)
    return report["calendar_receipts"]


@pytest.mark.asyncio
async def test_explicit_clock_catch_up_and_mailbox_isolation(workspace, monkeypatch):
    person = workspace
    tracker = person.tracker
    calls = []

    async def post(client, url, json):
        calls.append(json)
        assert "private" not in str(json)
        await notify_calendar(person, DUE + timedelta(days=2))
        return httpx.Response(
            200, json=dict(errcode=0), request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(ProjectError, match="time_required"):
        tracker.event(tracker.scope(), None, "2026-12-16", "private", "", False, True)
    tracker.event(tracker.scope(), None, "2026-12-16", "plain", "00:00", False)
    event = add(person)
    await notify_calendar(person, DUE - timedelta(seconds=1))
    assert not calls
    await notify_calendar(person, DUE + timedelta(days=1))
    await notify_calendar(person, DUE + timedelta(days=2))
    assert len(calls) == 1 and "1 项" in str(calls)
    assert receipts(person)[event["id"]] == dict(
        at="2026-12-17 00:30", channel="企业微信", result="机器人已接收"
    )
    account = person.store.config("account")
    person.store.set_config("account", {**account, "credential_ref": "b"})
    add(person)
    assert not receipts(person)
    await notify_calendar(person, DUE)
    person.store.set_config("account", account)
    await notify_calendar(person, DUE)
    assert len(calls) == 2
    tracker.event(
        tracker.scope(), event["id"], "2026-12-16", "updated", "00:35", False, True
    )
    assert not receipts(person)
    await notify_calendar(person, DUE + timedelta(minutes=5))
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_retry_rejection_but_not_unknown_or_local(workspace, monkeypatch):
    person = workspace
    calls = []

    async def post(client, url, json):
        calls.append(json)
        if len(calls) == 1:
            return httpx.Response(
                200, json=dict(errcode=1), request=httpx.Request("POST", url)
            )
        raise httpx.ReadTimeout("ambiguous")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    event = add(person)
    await notify_calendar(person, DUE)
    assert receipts(person)[event["id"]]["retry"] == "2026-12-16 00:35"
    await notify_calendar(person, DUE + timedelta(minutes=4))
    assert len(calls) == 1
    await notify_calendar(person, DUE + timedelta(minutes=5))
    assert "不自动重发" in receipts(person)[event["id"]]["result"]
    await notify_calendar(person, DUE + timedelta(days=1))
    person.state()["muted"] = True
    local = add(person)
    await notify_calendar(person, DUE)
    assert "仅在本机" in receipts(person)[local["id"]]["result"]
    person.state()["muted"] = False
    await notify_calendar(person, DUE + timedelta(days=2))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reschedule_only_fires_new_slot_and_rejects_stale_target(
    workspace, monkeypatch
):
    from local_host.calendar_reminders import apply_event
    from local_host.resume_screening import ScreeningError

    person = workspace
    tracker = person.tracker
    account, state = tracker.current()
    tracker.upgrade(account, state)
    from local_host.project_tracking import discovery_key

    key = discovery_key(account)
    step = dict(
        ref=dict(folder="INBOX", validity="4", uid=7),
        text="meeting",
        day="2026-12-16",
        clock="00:30",
        remind=True,
    )
    calls = []

    async def post(client, url, json):
        calls.append(json)
        return httpx.Response(
            200, json=dict(errcode=0), request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert apply_event(state, step, key, "a") == 1
    eid = state["report"]["events"][0]["id"]
    later = dict(step, clock="01:00", reschedule=True)
    assert apply_event(state, later, key, "b") == 1
    assert apply_event(state, later, key, "b") == 0
    assert len(state["report"]["events"]) == 1
    person.store.set_config(key, state)
    await notify_calendar(person, DUE)
    assert not calls
    for _ in range(2):
        await notify_calendar(person, DUE + timedelta(minutes=30))
    assert len(calls) == 1
    other = dict(
        later,
        ref=dict(step["ref"], uid=8),
        clock="02:00",
        reschedule_id=eid,
        expected_clock="00:30",
        expected_day=step["day"],
    )
    with pytest.raises(ScreeningError):
        apply_event(state, other, key, "c")
    other["expected_clock"] = "01:00"
    assert apply_event(state, other, key, "c") == 1
    assert state["report"]["events"][0]["id"] == eid
    assert len(state["event_sources"][eid]) == 2
