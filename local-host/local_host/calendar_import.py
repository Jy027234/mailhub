"""Bounded ICS snapshot import. Only UID, title and start are retained."""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from mailhub.projects import BUSINESS_TZ

from local_host.project_store import ProjectError
from local_host.project_tracking import ProjectTracker, discovery_key
from local_host.resume_screening import cache_key


def _events(text: str) -> list[dict[str, str]]:
    invalid = ProjectError("calendar_invalid", 422)
    if len(text.encode()) > 524288 or re.search(
        r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text
    ):
        raise invalid
    lines = (
        re.sub(r"\r?\n[ \t]", "", text.removeprefix("\ufeff")).strip("\r\n").split("\n")
    )
    stack: list[str] = []
    events: list[dict[str, str]] = []
    header: dict[str, str] = {}
    for index, raw in enumerate(lines):
        prop, sep, value = raw.rstrip("\r").partition(":")
        key, _, params = prop.upper().partition(";")
        if not sep or not re.fullmatch("[A-Z0-9-]+", key):
            raise invalid
        if key == "BEGIN":
            component = value.upper()
            if len(stack) >= 8 or (not stack and (index or component != "VCALENDAR")):
                raise invalid
            if component == "VEVENT":
                if stack != ["VCALENDAR"] or len(events) >= 500:
                    raise invalid
                events.append({})
            stack.append(component)
        elif key == "END":
            if not stack or stack.pop() != value.upper():
                raise invalid
        elif not stack:
            raise invalid
        elif len(stack) == 1 and key in {"METHOD", "VERSION"}:
            if key in header:
                raise invalid
            header[key] = value.upper()
        elif stack == ["VCALENDAR", "VEVENT"]:
            event = events[-1]
            if key in {"RRULE", "EXDATE", "RDATE", "EXRULE", "RECURRENCE-ID"}:
                event["reason"] = "不支持重复日程或例外日期"
            elif key in {"UID", "DTSTART", "SUMMARY", "STATUS"}:
                if key in event:
                    event["reason"] = "字段重复"
                if key == "DTSTART":
                    event["params"] = params
                elif params and not (
                    key == "SUMMARY" and re.fullmatch("LANGUAGE=[A-Z0-9-]+", params)
                ):
                    event["reason"] = "不支持的字段参数"
                event[key] = value
    if (
        stack
        or header.get("VERSION") != "2.0"
        or header.get("METHOD", "PUBLISH") != "PUBLISH"
        or not events
    ):
        raise invalid
    return events


def _start(event: dict[str, str]) -> tuple[str, str]:
    value = event.get("DTSTART", "")
    params = event.get("params", "")
    if params == "VALUE=DATE" and re.fullmatch("[0-9]{8}", value):
        dt = datetime.strptime(value, "%Y%m%d")
        clock = ""
    else:
        if params in {"", "VALUE=DATE-TIME"} and value.endswith("Z"):
            zone = UTC
            value = value[:-1]
        elif params == "TZID=ASIA/SHANGHAI":
            zone = BUSINESS_TZ
        else:
            raise ValueError
        if not re.fullmatch("[0-9]{8}T[0-9]{4}00", value):
            raise ValueError
        dt = (
            datetime.strptime(value, "%Y%m%dT%H%M%S")
            .replace(tzinfo=zone)
            .astimezone(BUSINESS_TZ)
        )
        clock = dt.strftime("%H:%M")
    if dt.year < 1900:
        raise ValueError
    return dt.date().isoformat(), clock


def import_calendar(
    tracker: ProjectTracker, scope: str, text: str, revision: str | None
) -> dict[str, Any]:
    # Like tracker.event, stay on the host event loop with no await between read and write.
    account, state = tracker._require(scope)
    incoming = _events(text)
    counts = Counter(e.get("UID") for e in incoming)
    current = {e["id"]: e for e in state.get("report", {}).get("events", [])}
    # Keep the last imported digest outside report so local deletes remain protected.
    baseline = state.get("calendar_imports", {}).copy()
    rows = []
    changes = []
    for item in incoming:
        uid = item.get("UID", "")
        title = re.sub(
            r"\\([,;\\nN])",
            lambda m: " " if m.group(1) in ("n", "N") else m.group(1),
            item.get("SUMMARY", ""),
        ).strip()
        reason = item.get("reason", "")
        if not uid.strip() or uid != uid.strip() or len(uid) > 512:
            reason = "UID 缺失或无效"
        elif counts[uid] > 1:
            reason = "文件内 UID 重复"
        elif uid.lower().endswith("@mailhub.local"):
            reason = "本机导出的日程"
        elif not title or len(title) > 100:
            reason = "名称为空或超过 100 字"
        elif item.get("STATUS", "").upper() == "CANCELLED":
            reason = "日程已取消"
        row = {"title": title[:100] or "无标题", "action": "跳过"}
        rows.append(row)
        if reason:
            row["reason"] = reason
            continue
        try:
            day, clock = _start(item)
        except (ValueError, OverflowError):
            row["reason"] = "开始日期、时区或秒数不支持"
            continue
        row.update(day=day, clock=clock)
        eid = cache_key("ics", scope, uid)[:32]
        event = dict(id=eid, title=title, day=day, clock=clock)
        previous = current.get(eid)
        if previous and cache_key(previous) != baseline.get(eid):
            row["reason"] = "本地已编辑"
        elif not previous and eid in baseline:
            row["reason"] = "本地已删除"
        elif previous == event:
            row["reason"] = "无变化"
        else:
            row["action"] = "更新" if previous else "新增"
            if previous:
                row["before"] = (
                    f"{previous['day']} {previous['clock'] or '全天'} {previous['title']}"
                )
            changes.append(event)
    version = cache_key(scope, text, rows)
    if revision is None:
        return {"revision": version, "rows": rows}
    if revision != version:
        raise ProjectError("project_revision_conflict")
    if changes:
        if "tracking" not in state:
            tracker.upgrade(account, state)
        for event in changes:
            current[event["id"]] = event
            baseline[event["id"]] = cache_key(event)
        updated = {
            **state,
            "calendar_imports": baseline,
            "report": {**state["report"], "events": list(current.values())},
        }
        tracker.data.set_config(discovery_key(account), updated)
        state.update(updated)
    return {"saved": len(changes)}
