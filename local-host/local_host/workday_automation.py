"""Optional account-scoped workday actions, controlled by explicit user preferences."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from urllib.parse import urlencode
import httpx

from local_host.resume_screening import ScreeningError, cache_key
from local_host.config import integration


def channels():
    return [
        k
        for k in ("wecom", "dingtalk")
        if integration("MAILHUB_" + k.upper() + "_TOKEN")
    ]


def endpoint(channel):
    if channel not in channels():
        raise ScreeningError("reference_unavailable")
    token = integration("MAILHUB_" + channel.upper() + "_TOKEN")
    if channel == "wecom":
        return "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?" + urlencode(
            {"key": token}
        )
    params = {"access_token": token}
    secret = integration("MAILHUB_DINGTALK_SECRET")
    if secret:
        stamp = str(int(time.time() * 1000))
        signed = hmac.new(
            secret.encode(), (stamp + "\n" + secret).encode(), hashlib.sha256
        ).digest()
        params.update(timestamp=stamp, sign=base64.b64encode(signed).decode())
    return "https://oapi.dingtalk.com/robot/send?" + urlencode(params)


async def notify_calendar(person, now):
    from local_host.calendar_reminders import deliver

    await deliver(person, now)


async def notify(person, now):
    account = person.key()
    state = person.state()
    if state["muted"] or state["temporary"] or not state.get("channel") or now.hour < 9:
        return
    channel = state["channel"]
    key = account + "/notification"
    day = str(now.date())
    previous = person.store.config(key) or {}
    incremental = previous.get("day") == day
    mode = state.get("delivery", "daily")
    if incremental and mode not in ("urgent", "overdue", "both"):
        return
    # One daily ledger per account, even if the robot or task wording changes.
    seen = dict(previous.get("seen", {})) if incremental else {}
    legacy = incremental and "seen" not in previous
    batch = {}
    for item in person.dashboard()["reminders"]:
        if item["dismissed"] or item.get("kind") == "review":
            continue
        task = item["task"]
        level = 2 if item["overdue"] else int(item["high"])
        if incremental and not legacy:
            last = seen.get(task, 0)
            urgent = mode in ("urgent", "both") and item["high"] and last < 1
            overdue = mode in ("overdue", "both") and item["overdue"] and last < 2
            if not urgent and not overdue:
                continue
        batch[task] = level
    if person.key() != account:
        return
    if legacy:
        # Legacy receipts lack item IDs. Establish a baseline without resending.
        person.store.set_config(key, {**previous, "seen": batch})
        return
    if not batch:
        return
    label = "新增或升级提醒" if incremental else "近期提醒"
    # Reserve before sending. Do not repeat a delivery with an uncertain outcome.
    status = dict(
        day=day,
        clock=now.strftime("%H:%M"),
        channel=channel,
        count=len(batch),
        incremental=incremental,
        seen={**seen, **batch},
        result="送达待确认",
    )
    person.store.set_config(key, status)
    result = "送达未确认，请检查机器人配置"
    try:
        async with httpx.AsyncClient(
            timeout=10, trust_env=False, follow_redirects=False
        ) as client:
            response = await client.post(
                endpoint(channel),
                json={
                    "msgtype": "text",
                    "text": {
                        "content": f"MailHub · {day} 有 {len(batch)} 项{label}，请打开本机工作台核对。"
                    },
                },
            )
            response.raise_for_status()
            reply = response.json()
            if isinstance(reply, dict) and type(reply.get("errcode")) is int:
                result = "机器人已接收" if reply["errcode"] == 0 else "机器人未接收"
    except ScreeningError:
        result = "未发送，请检查机器人配置"
    except (httpx.HTTPError, ValueError):
        pass
    if person.store.config(key) == status:
        person.store.set_config(key, {**status, "result": result})


async def learn_updates(person, now):
    from local_host.personal import Change

    state = person.state()
    if state["paused"] or state["temporary"] or person.lock.locked():
        return
    groups = person.groups()
    key = person.key()

    def command(action, project=""):
        return Change(
            action=action,
            scope=key[9:25],
            version=person.state()["version"],
            project=project,
        )

    if state.get("auto_style"):
        sent = [
            s["id"] for g in groups for s in g["sources"] if s["direction"] == "已发送"
        ]
        if sent and cache_key(sorted(sent)) != state.get("style_seen"):
            try:
                await person.change(command("style"))
            except ScreeningError as error:
                if error.code != "style_no_sample":
                    raise
                state["style_seen"] = cache_key(sorted(sent))
                person.save(key, state)
    for project in state.get("subscriptions", []):
        if person.key() != key:
            return
        current = person.state()
        if (
            project not in current.get("subscriptions", [])
            or current["paused"]
            or current["temporary"]
        ):
            continue
        if current.get("research_status", {}).get(project, {}).get("day") == str(
            now.date()
        ):
            continue
        try:
            await person.change(command("gather", project))
        except ScreeningError as error:
            if error.code not in (
                "reference_no_match",
                "reference_empty",
                "reference_unavailable",
                "reference_source_invalid",
            ):
                raise
            current.setdefault("research_status", {})[project] = dict(
                day=str(now.date()), result=error.code
            )
            person.save(key, current)
