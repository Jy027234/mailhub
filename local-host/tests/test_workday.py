"""Workday evidence, isolated references and optional notifications."""

from types import SimpleNamespace
from datetime import datetime
import pytest
import httpx
from local_host import workday_automation as auto
from local_host.resume_screening import ScreeningError


@pytest.mark.asyncio
async def test_delivery_is_opt_in_count_only_once(monkeypatch):
    monkeypatch.setenv("MAILHUB_DINGTALK_TOKEN", "dummy")
    monkeypatch.setenv("MAILHUB_DINGTALK_SECRET", "dummy-secret")
    settings = dict(temporary=False, muted=False)
    storage = {}
    requests = []

    async def post(client, url, json):
        assert "sign=" in url
        requests.append(json)
        return httpx.Response(
            200, json=dict(errcode=0), request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    p = SimpleNamespace(
        key=lambda: "A",
        state=lambda: settings,
        dashboard=lambda: dict(reminders=[dict(project="secret", dismissed=False)]),
        store=SimpleNamespace(config=storage.get, set_config=storage.__setitem__),
    )
    stamp = datetime(2026, 12, 15, 10)
    await auto.notify(p, stamp)
    assert not requests
    settings.update(channel="dingtalk")
    await auto.notify(p, stamp)
    await auto.notify(p, stamp)
    assert len(requests) == 1 and "secret" not in str(requests)
    assert storage["A/notification"]["result"] == "机器人已接收"


@pytest.mark.asyncio
async def test_recommendations_preserve_user_marks_and_reject_foreign_sources(
    monkeypatch,
):
    pytest.importorskip("agentctl")
    from local_host import workday

    group = dict(
        id="g",
        name="报价",
        latest=str(workday.today()),
        status="",
        summary="",
        sources=[
            dict(
                id="s",
                direction="收件",
                at=str(workday.today()),
                label="报价",
                subject="询价",
            )
        ],
        tasks=[
            dict(id=k, source="s", done=False, estimated=False, due=None, text=k)
            for k in ("t1", "t2")
        ],
    )
    state = dict(temporary=False, paused=False)
    p = SimpleNamespace(
        service=SimpleNamespace(model_settings=lambda: None),
        tracker=SimpleNamespace(scope=lambda: "current"),
        state=lambda: state,
        context=lambda: {},
        groups=lambda: [group],
    )

    async def model(*args, **kwargs):
        return dict(
            today="核对报价",
            week="收到询价",
            risk="",
            order=[
                dict(id=k, level="normal", reason="待核对")
                for k in ("t2", "other", "t1")
            ],
        )

    monkeypatch.setattr(workday, "call_structured_model", model)
    await workday.generate(p, state)
    report = dict(groups=[group], markdown="")
    workday.enrich(p, report)
    assert not report["priorities"][0]["high"]
    assert list(report["agenda"]["meta"]) == ["t2", "t1"]
    state["marks"] = {"t1": "pin", "t2": "lower"}
    workday.enrich(p, report)
    assert report["priorities"][0]["id"] == "t1"
    group["tasks"][0]["done"] = True
    workday.enrich(p, report)
    assert not report["priorities"] and not report["agenda"]["summary"]
    for scope, source in [("other", "s"), ("current", "wrong")]:
        with pytest.raises(ScreeningError):
            workday.selection(p, dict(scope=scope, source=source, task="t2"))
