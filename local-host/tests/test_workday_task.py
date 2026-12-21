"""Scheduled synthesis under the actual SDK with synthetic host data."""

from unittest.mock import AsyncMock

import pytest

from local_host import workday
from local_host.workday_task import scheduled_brief
from test_workspace_assist import desk as desk, screening, settings  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture
def scheduled(desk, monkeypatch):
    person = desk[0].personal
    groups = [
        dict(
            id="p",
            name="试点",
            latest="2026-12-17",
            status="核对中",
            summary="收到来信",
            sources=[],
            tasks=[dict(id="t", text="核对", done=False)],
        )
    ]
    monkeypatch.setattr(person, "groups", lambda: groups)
    tracking = {"enabled": True}
    monkeypatch.setattr(person.tracker, "current", lambda: ({}, {"tracking": tracking}))
    writer = AsyncMock(
        return_value=dict(
            today="核对试点",
            risk="",
            week="收到来信",
            order=[dict(id="t", reason="新来信", level="normal")],
        )
    )
    monkeypatch.setattr(workday, "call_structured_model", writer)
    return person, tracking, writer


async def test_brief_replays_without_second_model_run(scheduled):
    person, tracking, writer = scheduled
    state = person.state()
    first = await scheduled_brief(person, state)
    assert state["brief"]["order"][0]["id"] == "t"
    await scheduled_brief(person, state)
    if first is None:
        writer.assert_awaited_once()
        return
    from agentctl.eval.task_assist import (
        TaskAssistExpectation,
        TaskAssistObservation,
        evaluate_task_assist,
    )

    assert first["stage"] == 2
    replay = person.state()
    assert await scheduled_brief(person, replay) == first
    assert replay["brief"] == state["brief"]
    assert "无日期 1 项" in str(writer.await_args.kwargs["payload"])
    writer.assert_awaited_once()
    report = evaluate_task_assist(
        {"brief": TaskAssistExpectation("completed", ("brief",), max_clarifications=0)},
        {
            "brief": TaskAssistObservation(
                first, writer.await_count - 1, clarifications=0
            )
        },
    )
    assert report["passed"]
    tracking["enabled"] = False
    assert await scheduled_brief(person, person.state()) is None


async def test_tracking_revoked_during_brief(scheduled):
    pytest.importorskip("agentctl.embed.task_background")
    person, tracking, writer = scheduled

    async def change(*a, **kw):
        tracking["enabled"] = False
        return writer.return_value

    writer.side_effect = change
    state = person.state()
    with pytest.raises((PermissionError, workday.ScreeningError)):
        await scheduled_brief(person, state)
    assert not state.get("brief")
    writer.assert_awaited_once()
