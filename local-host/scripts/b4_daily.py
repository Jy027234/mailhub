"""B4 daily digest: bounded autonomy cycles and a local review report.

Runs one recommend-only cycle per active connection, then writes an HTML digest
of synchronized mail and candidate states. See scripts/install_daily_task.ps1.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, date, datetime, tzinfo
from html import escape
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx

MAILHUB_URL = "http://127.0.0.1:8000"
TENANT = "b4-tenant"
SUBJECT = "b4-user"
_LIST_LIMIT = 200
_CYCLE_LIMIT = 10
_DISPLAY_LIMIT = 20

_STYLE = """
body{font-family:system-ui,'Segoe UI',sans-serif;max-width:52rem;margin:2rem auto;
padding:0 1rem;color:#1a1a1a;line-height:1.6}
h1{border-bottom:2px solid #2563eb;padding-bottom:.4rem}
h2{margin-top:2rem;color:#2563eb}
.card{border:1px solid #e5e7eb;border-radius:8px;padding:.8rem 1rem;margin:.6rem 0;
background:#fafafa}
.meta{color:#6b7280;font-size:.85rem}
.cmd{font-family:Consolas,monospace;background:#1f2937;color:#e5e7eb;padding:.3rem .6rem;
border-radius:4px;font-size:.85rem}
.tag{display:inline-block;background:#dbeafe;color:#1d4ed8;border-radius:4px;
padding:0 .5rem;font-size:.8rem;margin-right:.4rem}
.warn{color:#b45309}
"""

_CANDIDATE_SECTIONS = {
    "applied": "已应用候选",
    "proposed": "待审核候选",
    "approved": "已批准、待应用候选",
    "rejected": "今日驳回记录",
}
_CANDIDATE_FIELDS = {
    "risks": "风险",
    "commitments": "承诺",
    "decisions": "决定",
    "due_date_refs": "截止日期",
}


def _api_auth_header() -> dict[str, str]:
    token = os.environ.get("MAILHUB_API_AUTH_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def load_env() -> None:
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if not env_file.exists():
        print("local-host/.env not found")
        sys.exit(2)
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if value.strip():
            os.environ.setdefault(name.strip(), value.strip())


class DailyApiError(Exception):
    pass


def _response_data(response: httpx.Response, expected_status: int) -> Any:
    if response.status_code != expected_status:
        raise DailyApiError(f"HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise DailyApiError("响应 JSON 无效") from exc
    if not isinstance(data, dict) or "data" not in data:
        raise DailyApiError("响应缺少 data")
    return data["data"]


def _list_data(
    client: httpx.Client, headers: dict[str, str], collection: str, **params: str | int
) -> list[dict[str, Any]]:
    response = client.get(
        f"{MAILHUB_URL}/v1/mail/{collection}", headers=headers, params=params
    )
    data = _response_data(response, 200)
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise DailyApiError("响应不是有效的记录列表")
    return data


def _local_date(value: object, zone: tzinfo | None) -> date:
    if not isinstance(value, str):
        raise DailyApiError("记录缺少有效时间")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise DailyApiError("记录时间无效") from exc
    if timestamp.tzinfo is None:
        raise DailyApiError("记录时间缺少时区")
    return timestamp.astimezone(zone).date()


def run_autonomy(
    client: httpx.Client, headers: dict[str, str], connection_id: str
) -> dict[str, Any]:
    created = client.post(
        f"{MAILHUB_URL}/v1/mail/autonomy/runs",
        headers=headers,
        json={
            "connection_id": connection_id,
            "limit": _CYCLE_LIMIT,
            "message_limit": _CYCLE_LIMIT,
            "replay_key": f"daily-{uuid4()}",
        },
    )
    job = _response_data(created, 202)
    try:
        run_id = UUID(job["run_id"])
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise DailyApiError("自主周期响应缺少有效 ID") from exc
    run = client.post(
        f"{MAILHUB_URL}/v1/mail/autonomy/runs/{run_id}:run", headers=headers
    )
    data = _response_data(run, 200)
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise DailyApiError("响应缺少自主周期状态")
    return data


def _warn(message: str) -> str:
    return f'<p class="warn">{escape(message)}</p>'


def _render_autonomy(
    client: httpx.Client, headers: dict[str, str]
) -> tuple[list[str], bool, bool]:
    """Return account coverage rows, whether coverage is uncertain, and failure."""
    rows = [
        "<h2>连接与处理覆盖</h2>",
        f'<p class="meta">每个活动连接执行一轮，单轮最多同步 {_CYCLE_LIMIT} 条、'
        f"分析 {_CYCLE_LIMIT} 封。邮件列表范围为当前账户下 MailHub 已同步的记录。</p>",
    ]
    try:
        connections = _list_data(client, headers, "connections")
    except (DailyApiError, httpx.RequestError) as exc:
        return rows + [_warn(f"无法获取连接列表（{_error_label(exc)}）。")], True, True

    active = [item for item in connections if item.get("status") == "active"]
    if not active:
        return rows + [_warn("没有活动连接，无法核对邮箱同步或分析覆盖。")], True, True
    rows.append(
        f'<p class="meta">活动连接 {len(active)} 个，其他连接 {len(connections) - len(active)} 个。</p>'
    )
    incomplete = failed = False
    for item in active:
        connection_id = item.get("connection_id")
        if not isinstance(connection_id, str) or not connection_id:
            rows.append(_warn("活动连接缺少 ID，无法运行自主周期。"))
            incomplete = failed = True
            continue
        label = f"连接 {item.get('email_address') or connection_id}"
        try:
            cycle = run_autonomy(client, headers, connection_id)
        except (DailyApiError, httpx.RequestError) as exc:
            rows.append(_warn(f"{label}：自主周期失败（{_error_label(exc)}）。"))
            incomplete = failed = True
            continue

        status = cycle["status"]
        analyzed = cycle.get("analyzed_message_ids")
        analyzed_text = (
            f"，已分析 {len(analyzed)} 封" if isinstance(analyzed, list) else ""
        )
        rows.append(
            f'<p class="meta">{escape(label)}：{escape(status)}{analyzed_text}。</p>'
        )
        if status != "completed":
            rows.append(_warn(f"{label}：自主周期未完成，邮件或分析覆盖可能不全。"))
            incomplete = failed = True

        sync = cycle.get("sync_result")
        if not isinstance(sync, dict):
            sync = {}
        fetched = sync.get("fetched_count")
        if (
            type(fetched) is not int
            or fetched >= _CYCLE_LIMIT
            or sync.get("reset_required")
        ):
            rows.append(
                _warn(f"{label}：本轮同步覆盖未确认，邮箱中可能还有未同步记录。")
            )
            incomplete = True

        pending = sync.get("analysis_pending_count")
        retry = sync.get("analysis_retry_count")
        review = sync.get("analysis_review_count")
        observed = sync.get("observed_pending_count")
        if type(pending) is not int or type(retry) is not int:
            rows.append(_warn(f"{label}：接口未提供完整的分析积压统计。"))
            incomplete = True
        elif (
            pending
            or retry
            or (type(review) is int and review > 0)
            or (type(observed) is int and observed > 0)
        ):
            details = f"待分析 {pending} 封，其中待重试 {retry} 封"
            if type(review) is int and review > 0:
                details += f"，待人工处理 {review} 封"
            if type(observed) is int and observed > 0:
                details += f"，待投递邮件观察事件 {observed} 条"
            oldest = sync.get("analysis_oldest_pending_at")
            if isinstance(oldest, str):
                details += f"，最早待处理时间 {oldest}"
            rows.append(_warn(f"{label}：{details}。"))
            incomplete = True
    return rows, incomplete, failed


def _error_label(exc: DailyApiError | httpx.RequestError) -> str:
    return str(exc) if isinstance(exc, DailyApiError) else type(exc).__name__


def _render_list_heading(
    title: str, items: list[dict[str, Any]], limited: bool, unit: str
) -> str:
    qualifier = "已取得 " if limited else ""
    return f"<h2>{title}（{qualifier}{len(items)} {unit}）</h2>"


def _render_messages(
    client: httpx.Client,
    headers: dict[str, str],
    today: date,
    zone: tzinfo | None,
    incomplete: bool,
) -> tuple[list[str], bool]:
    title = "今日已同步邮件"
    try:
        messages = _list_data(client, headers, "messages", limit=_LIST_LIMIT)
        today_messages = [
            item
            for item in messages
            if _local_date(item.get("received_at"), zone) == today
        ]
    except (DailyApiError, httpx.RequestError) as exc:
        return [
            f"<h2>{title}</h2>",
            _warn(f"无法确定今日邮件数量（{_error_label(exc)}）。"),
        ], True

    limited = len(messages) >= _LIST_LIMIT
    rows = [_render_list_heading(title, today_messages, limited or incomplete, "封")]
    if limited:
        rows.append(_warn(f"邮件接口返回上限为 {_LIST_LIMIT} 封，今日统计可能不全。"))
    if incomplete:
        rows.append(_warn("同步或分析覆盖未确认，今日邮件和分析结果可能不全。"))
    if not today_messages and not (incomplete or limited):
        rows.append('<p class="meta">已同步记录中今日没有新邮件。</p>')
    if len(today_messages) > _DISPLAY_LIMIT:
        rows.append(f'<p class="meta">仅展示最近 {_DISPLAY_LIMIT} 封。</p>')
    for item in today_messages[:_DISPLAY_LIMIT]:
        subject = escape(str(item.get("subject") or "(无主题)"))
        sender = escape(str(item.get("sender_address") or "未知发件人"))
        rows.append(
            f'<div class="card"><strong>{subject}</strong><br><span class="meta">来自 {sender}</span></div>'
        )
    return rows, False


def _render_candidate(item: dict[str, Any], status: str) -> str:
    candidate_id = str(item.get("candidate_id") or "")
    if status == "rejected":
        return f'<div class="card">候选 ID {escape(candidate_id)}</div>'
    payload = item.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    title = escape(str(payload.get("title") or payload.get("summary") or "(无标题)"))
    candidate_type = escape(str(item.get("candidate_type") or ""))
    body = [f'<span class="tag">{candidate_type}</span><strong>{title}</strong>']
    for key, label in _CANDIDATE_FIELDS.items():
        values = payload.get(key)
        if isinstance(values, list) and values:
            body.append(
                f'<br><span class="tag">{label}</span>'
                + "；".join(escape(str(v)) for v in values)
            )
    if status == "proposed":
        try:
            command_id = UUID(candidate_id)
        except ValueError:
            body.append(
                '<br><span class="warn">候选 ID 无效，无法生成审核命令。</span>'
            )
        else:
            command = f"python scripts\\b4_apply.py --candidate {command_id}"
            body.append(
                f'<br><code class="cmd">{command}</code>　<code class="cmd">{command} --reject</code>'
            )
    return f'<div class="card">{"".join(body)}</div>'


def _render_candidates(
    client: httpx.Client, headers: dict[str, str], today: date, zone: tzinfo | None
) -> tuple[list[str], bool]:
    rows: list[str] = []
    failed = False
    for status, title in _CANDIDATE_SECTIONS.items():
        try:
            candidates = _list_data(
                client, headers, "candidates", status=status, limit=_LIST_LIMIT
            )
            # State can change between independent reads. Never render content
            # in a section whose state the returned record does not confirm.
            if any(item.get("status") != status for item in candidates):
                raise DailyApiError("响应包含与查询状态不符的候选")
            limited = len(candidates) >= _LIST_LIMIT
            if status == "rejected":
                candidates = [
                    item
                    for item in candidates
                    if _local_date(item.get("updated_at"), zone) == today
                ]
        except (DailyApiError, httpx.RequestError) as exc:
            rows.extend(
                [
                    f"<h2>{title}</h2>",
                    _warn(f"无法获取此状态的候选（{_error_label(exc)}）。"),
                ]
            )
            failed = True
            continue

        rows.append(_render_list_heading(title, candidates, limited, "条"))
        if status == "applied":
            rows.append(
                '<p class="meta">按 MailHub 当前候选状态列出，时间范围不限。项目写回及记录有效性以项目系统为准。</p>'
            )
        if status == "rejected":
            rows.append(
                '<p class="meta">仅列出今日更新且当前仍为驳回状态的候选 ID。</p>'
            )
        if limited:
            rows.append(
                _warn(f"此状态的候选接口返回上限为 {_LIST_LIMIT} 条，统计可能不全。")
            )
        if status != "proposed" and len(candidates) > _DISPLAY_LIMIT:
            rows.append(f'<p class="meta">仅展示接口返回的前 {_DISPLAY_LIMIT} 条。</p>')
            candidates = candidates[:_DISPLAY_LIMIT]
        rows.extend(_render_candidate(item, status) for item in candidates)
    return rows, failed


def build_report(
    client: httpx.Client,
    headers: dict[str, str],
    now: datetime,
    zone: tzinfo | None = None,
) -> tuple[str, bool]:
    local_now = now.astimezone(zone)
    today = local_now.date()
    autonomy, incomplete, autonomy_failed = _render_autonomy(client, headers)
    messages, messages_failed = _render_messages(
        client, headers, today, zone, incomplete
    )
    candidates, candidates_failed = _render_candidates(client, headers, today, zone)
    rows = [
        "<h1>MailHub 每日摘要</h1>",
        f'<p class="meta">生成时间 {local_now:%Y-%m-%d %H:%M %z}（本地时间）</p>',
        *autonomy,
        *messages,
        *candidates,
    ]
    return (
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        f"<title>MailHub 每日摘要 {today}</title><style>{_STYLE}</style></head>"
        f"<body>{''.join(rows)}</body></html>",
        autonomy_failed or messages_failed or candidates_failed,
    )


def main() -> int:
    load_env()
    headers = {
        "X-MailHub-Tenant": TENANT,
        "X-MailHub-Subject": SUBJECT,
        **_api_auth_header(),
    }
    now = datetime.now(UTC)
    with httpx.Client(timeout=900.0, follow_redirects=False) as client:
        report, failed = build_report(client, headers, now)

    reports_dir = Path(__file__).resolve().parents[1] / "reports"
    reports_dir.mkdir(exist_ok=True)
    report_path = reports_dir / f"daily-{now.astimezone().date()}.html"
    report_path.write_text(report, encoding="utf-8")
    if failed:
        print(f"[FAIL] 报告包含取数或处理失败：{report_path}")
        return 2
    print(f"报告：{report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
