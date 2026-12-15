"""Per-mailbox, minute-resolution alarms. The host runs a single event loop."""

from __future__ import annotations

from datetime import timedelta

import httpx
from mailhub.projects import BUSINESS_TZ

from local_host.resume_screening import ScreeningError, cache_key

_LABELS = {"wecom": "企业微信", "dingtalk": "钉钉"}


def apply_event(state, step, key, message_id):
    """Apply one reviewed plan item, retaining the identity of a rescheduled alarm."""
    events = state["report"]["events"]
    sources = state.setdefault("event_sources", {})
    origin = cache_key(key, step["ref"])
    title, day, clock = step["text"], step["day"], step["clock"]
    target = step.get("reschedule_id")
    if step.get("reschedule") or target:
        matches = [
            event
            for event in events
            if sources.get(event["id"])
            and (event["id"] == target if target else origin in sources[event["id"]])
        ]
        if len(matches) > 1:
            matches = [event for event in matches if event["title"] == title]
        if len(matches) != 1:
            raise ScreeningError("mail_selection_changed")
        event = matches[0]
        if target and (event["day"], event["clock"]) != (
            step.get("expected_day"),
            step.get("expected_clock"),
        ):
            raise ScreeningError("mail_selection_changed")
        if (event.get("remind") or step.get("remind")) and not clock:
            raise ScreeningError("mail_selection_changed")
        updated = {**event, "day": day, "clock": clock}
        if step.get("remind"):
            updated["remind"] = True
        if event == updated:
            return 0
        event.update(updated)
        if origin not in sources[event["id"]]:
            sources[event["id"]].append(origin)
        return 1

    existing = next(
        (
            e
            for e in events
            if (e["title"], e["day"], e["clock"]) == (title, day, clock)
        ),
        None,
    )
    if existing:
        if step.get("remind") and not existing.get("remind"):
            existing["remind"] = True
            return 1
        return 0
    eid = cache_key("event", key, message_id, title, day, clock)[:32]
    event = dict(id=eid, title=title, day=day, clock=clock)
    if step.get("remind"):
        event["remind"] = True
    events.append(event)
    sources[eid] = [origin]
    return 1


def _slot(event):
    return f"{event['id']}/{event['day']} {event['clock']}"


def _channel(state):
    if state.get("temporary") or state.get("muted"):
        return ""
    channel = state.get("channel")
    return channel if channel in _LABELS else ""


def annotate(person, report):
    """Only attach display data to the response, never to ICS revisions."""
    from local_host.workday_automation import channels

    state = person.state()
    channel = _channel(state)
    label = _LABELS.get(channel, "")
    if label and channel not in channels():
        label += "（机器人未配置）"
    report["calendar_channel"] = label
    ledger = person.store.config(person.key() + "/calendar") or {}
    report["calendar_receipts"] = {
        event["id"]: ledger[_slot(event)]
        for event in report["events"]
        if event.get("remind") and _slot(event) in ledger
    }


async def deliver(person, now):
    from local_host.workday_automation import endpoint

    account, snapshot = person.tracker.current()
    if not account:
        return
    key = person.key()
    ledger_key = key + "/calendar"
    ledger = person.store.config(ledger_key) or {}
    local = (
        now.astimezone(BUSINESS_TZ) if now.tzinfo else now.replace(tzinfo=BUSINESS_TZ)
    )
    stamp = local.strftime("%Y-%m-%d %H:%M")
    batch = []
    for event in snapshot.get("report", {}).get("events", []):
        if not event.get("remind") or not event.get("clock"):
            continue
        if f"{event['day']} {event['clock']}" > stamp:
            continue
        slot = _slot(event)
        previous = ledger.get(slot)
        if previous and (not previous.get("retry") or previous["retry"] > stamp):
            continue
        batch.append(slot)
    if not batch or person.key() != key:
        return
    channel = _channel(person.state())
    # Reserve all due slots before the first await. Ambiguous outcomes (including
    # interruption after reservation) must never be replayed by a later tick.
    receipt = dict(
        at=stamp,
        channel=_LABELS.get(channel, ""),
        result="送达待确认" if channel else "已到时，仅在本机记录",
    )
    ledger.update(dict.fromkeys(batch, receipt))
    person.store.set_config(ledger_key, ledger)
    if not channel:
        return
    result = "送达未确认，不自动重发"
    retry = False
    try:
        url = endpoint(channel)
        async with httpx.AsyncClient(
            timeout=10, trust_env=False, follow_redirects=False
        ) as client:
            response = await client.post(
                url,
                json={
                    "msgtype": "text",
                    "text": {
                        "content": f"MailHub · 有 {len(batch)} 项日程提醒已到时，请打开本机日历核对。"
                    },
                },
            )
            response.raise_for_status()
            reply = response.json()
            if isinstance(reply, dict) and type(reply.get("errcode")) is int:
                retry = reply["errcode"] != 0
                result = "机器人未接收" if retry else "机器人已接收"
    except (
        ScreeningError,
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
    ):
        result = "未发送，请检查机器人配置或网络"
        retry = True
    except httpx.HTTPStatusError as exc:
        if 400 <= exc.response.status_code < 500 and exc.response.status_code != 408:
            result = "机器人拒绝请求"
            retry = True
    except (httpx.HTTPError, ValueError):
        pass

    final = {**receipt, "result": result}
    if retry:
        final["retry"] = (local + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
    current = person.store.config(ledger_key) or {}
    for slot in batch:
        if current.get(slot) == receipt:
            current[slot] = final
    person.store.set_config(ledger_key, current)
