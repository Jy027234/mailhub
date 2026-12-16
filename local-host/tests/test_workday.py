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
        dashboard=lambda: dict(
            reminders=[
                dict(
                    task="t",
                    project="secret",
                    dismissed=False,
                    high=True,
                    overdue=False,
                ),
                dict(
                    task="local",
                    kind="review",
                    due=None,
                    dismissed=False,
                    high=True,
                    overdue=False,
                ),
            ]
        ),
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
    assert storage["A/notification"]["seen"] == {"t": 1}
    settings.update(delivery="both")
    await auto.notify(p, stamp)
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_incremental_delivery_reserves_each_escalation_across_channels(
    monkeypatch,
):
    for name in ("WECOM", "DINGTALK"):
        monkeypatch.setenv("MAILHUB_" + name + "_TOKEN", "dummy")
    settings = dict(temporary=False, muted=False, channel="wecom")
    storage = {}
    calls = []
    rows = [dict(task="private", high=False, overdue=False, dismissed=False)]
    account = "A"
    person = SimpleNamespace(
        key=lambda: account,
        state=lambda: settings,
        dashboard=lambda: dict(reminders=rows),
        store=SimpleNamespace(config=storage.get, set_config=storage.__setitem__),
    )
    stamp = datetime(2026, 12, 15, 9)

    async def post(client, url, json):
        assert "private" not in str(json)
        assert storage[account + "/notification"]["result"] == "送达待确认"
        calls.append(json["text"]["content"])
        if len(calls) == 2:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(
            200,
            json=dict(errcode=1 if len(calls) == 3 else 0),
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await auto.notify(person, stamp.replace(hour=8))
    assert not calls
    await auto.notify(person, stamp)
    rows[0]["high"] = True
    await auto.notify(person, stamp)
    settings.update(delivery="overdue")
    await auto.notify(person, stamp)
    assert len(calls) == 1
    settings.update(delivery="urgent", muted=True)
    await auto.notify(person, stamp)
    settings.update(muted=False, temporary=True)
    await auto.notify(person, stamp)
    settings.update(temporary=False)
    rows.append(dict(task="private2", high=True, overdue=True, dismissed=True))
    await auto.notify(person, stamp)
    assert len(calls) == 2 and "1 项新增或升级提醒" in calls[-1]
    assert "送达未确认" in storage["A/notification"]["result"]
    settings.update(channel="dingtalk")
    await auto.notify(person, stamp)
    rows[0]["overdue"] = True
    await auto.notify(person, stamp)
    assert len(calls) == 2
    settings.update(delivery="both")
    await auto.notify(person, stamp)
    await auto.notify(person, stamp)
    assert len(calls) == 3 and storage["A/notification"]["result"] == "机器人未接收"
    rows[1]["dismissed"] = False
    await auto.notify(person, stamp)
    assert len(calls) == 4 and "1 项新增或升级提醒" in calls[-1]
    account = "B"
    await auto.notify(person, stamp)
    assert len(calls) == 5 and "2 项近期提醒" in calls[-1]
    await auto.notify(person, stamp.replace(day=16))
    assert len(calls) == 6 and "2 项近期提醒" in calls[-1]
    storage["B/notification"].pop("seen")  # Receipt from a pre-upgrade client.
    await auto.notify(person, stamp.replace(day=16))
    assert len(calls) == 6
    rows.append(dict(task="private3", high=True, overdue=False, dismissed=False))
    await auto.notify(person, stamp.replace(day=16))
    assert len(calls) == 7 and "1 项新增或升级提醒" in calls[-1]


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
        service=SimpleNamespace(model_settings=lambda purpose="": None),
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


@pytest.mark.asyncio
async def test_workday_batches_keep_coverage_and_retry(monkeypatch):
    import json

    pytest.importorskip("agentctl")
    from local_host import workday

    state = dict(temporary=False, paused=False)
    tasks = [
        dict(id=str(i), text="核对合同" * 130, quote="签收" * 60, done=False)
        for i in range(116)
    ]
    group = dict(
        id="g",
        name="合同",
        status="跟进",
        latest=str(workday.today()),
        summary="",
        sources=[],
        tasks=tasks,
    )
    p = SimpleNamespace(
        service=SimpleNamespace(model_settings=lambda _: None),
        groups=lambda: [group],
        state=lambda: state,
        context=lambda: {},
    )
    visits = []

    async def ask(*args, payload, **kwargs):
        assert (
            len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) <= 24000
        )
        ids = [t["id"] for g in payload.get("projects", []) for t in g["tasks"]]
        if ids:
            visits.extend(ids)
            if "46" in ids and len(visits) <= 116:
                raise workday.GatewayError("model_gateway_timeout")
        return dict(
            today="核对合同",
            week="有新进展",
            risk="",
            order=[dict(id=i, level="normal", reason="待核对") for i in ids],
        )

    monkeypatch.setattr(workday, "call_structured_model", ask)
    await workday.generate(p, state)
    assert visits == [t["id"] for t in tasks]
    assert state["brief"]["partial"] and "46" not in {
        p["id"] for p in state["brief"]["order"]
    }
    await workday.generate(p, state, force=True)
    assert not state["brief"]["partial"] and len(state["brief"]["order"]) == 116


def test_personal_tasks_require_explicit_uncontested_ownership():
    pytest.importorskip("agentctl")
    from local_host import workday

    facts = [
        dict(kind="role", project="旧记录"),
        dict(kind="role", project="待定", ownership="unknown"),
        dict(kind="role", project="已交接", ownership="observer"),
        dict(kind="role", project="负责", ownership="owner"),
        dict(kind="role", project="冲突", ownership="owner"),
        dict(kind="role", project="冲突", ownership="observer"),
    ]
    person = SimpleNamespace(
        state=lambda: dict(temporary=False, paused=False),
        context=lambda: dict(preferences=dict(confirmed=facts)),
    )
    report = dict(
        groups=[
            dict(
                name=name,
                latest=str(workday.today()),
                sources=[],
                tasks=[
                    dict(
                        id=name,
                        done=False,
                        due=None,
                        text=name,
                        estimated=False,
                        source="s",
                    )
                ],
            )
            for name in ("旧记录", "待定", "已交接", "负责", "冲突")
        ]
    )
    workday.enrich(person, report)
    assert [k for k, item in report["agenda"]["meta"].items() if item["mine"]] == [
        "负责"
    ]
