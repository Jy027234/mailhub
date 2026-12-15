import json
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from scripts.b4_daily import build_report

LOCAL_ZONE = timezone(timedelta(hours=8))
REPORT_TIME = datetime(2026, 12, 13, 17, tzinfo=UTC)


def _ok(data, status=200):
    return httpx.Response(status, json={"data": data})


def _report(*, messages, candidates=None, connections=None, cycles=None):
    active = connections if connections is not None else [str(uuid4())]
    run_connections = []
    runs = iter(cycles or [{}] * len(active))

    def handler(request):
        path = request.url.path
        if path.endswith("/connections"):
            return _ok(
                [{"status": "active", "connection_id": item} for item in active]
                + [{"status": "revoked", "connection_id": str(uuid4())}]
            )
        if path.endswith("/autonomy/runs"):
            assert request.method == "POST"
            body = json.loads(request.content)
            run_connections.append(body["connection_id"])
            return _ok({"run_id": str(uuid4())}, 202)
        if path.endswith(":run"):
            return _ok(
                {
                    "status": "completed",
                    "analyzed_message_ids": [],
                    "sync_result": {
                        "fetched_count": 0,
                        "analysis_pending_count": 0,
                        "analysis_retry_count": 0,
                        "observed_pending_count": 0,
                    },
                    **next(runs),
                }
            )
        assert request.url.params["limit"] == "200"
        if path.endswith("/messages"):
            if isinstance(messages, Exception):
                raise messages
            return messages if isinstance(messages, httpx.Response) else _ok(messages)
        assert path.endswith("/candidates")
        section = (candidates or {}).get(request.url.params["status"], [])
        return section if isinstance(section, httpx.Response) else _ok(section)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report, failed = build_report(client, {}, REPORT_TIME, LOCAL_ZONE)
    return report, failed, run_connections


def test_daily_uses_local_day_all_active_connections_and_distinct_candidate_states():
    active = [str(uuid4()), str(uuid4())]
    candidate_id = str(uuid4())
    rejected_id = str(uuid4())
    report, failed, run_connections = _report(
        connections=active,
        messages=[
            {"subject": "本地今日 <会议>", "received_at": "2026-12-13T16:00:00Z"},
            {"subject": "本地昨日", "received_at": "2026-12-13T15:59:59Z"},
        ],
        candidates={
            "applied": [
                {"status": "applied", "payload": {"decisions": ["按计划交付"]}},
            ],
            "proposed": [
                {
                    "status": "proposed",
                    "candidate_id": candidate_id,
                    "payload": {"decisions": ["改到 22 日"]},
                },
            ],
            "approved": [
                {"status": "approved", "payload": {"summary": "尚待执行"}},
            ],
            "rejected": [
                {
                    "status": "rejected",
                    "candidate_id": rejected_id,
                    "updated_at": "2026-12-13T16:00:00Z",
                    "payload": {"decisions": ["停止交付"]},
                },
                {
                    "status": "rejected",
                    "candidate_id": "yesterday-rejection",
                    "updated_at": "2026-12-13T15:59:59Z",
                },
            ],
        },
    )

    assert not failed
    assert run_connections == active
    assert "2026-12-14 01:00 +0800" in report
    assert "今日已同步邮件（1 封）" in report
    assert "本地今日 &lt;会议&gt;" in report
    assert "本地昨日" not in report
    applied, remainder = report.split("已应用候选（1 条）")[1].split(
        "待审核候选（1 条）"
    )
    proposed, approved = remainder.split("已批准、待应用候选（1 条）")
    assert "按计划交付" in applied
    assert "改到 22 日" in proposed
    assert "尚待执行" in approved
    assert "项目写回及记录有效性以项目系统为准" in applied
    assert f"--candidate {candidate_id} --reject" in proposed
    assert rejected_id in report
    assert "停止交付" not in report
    assert "yesterday-rejection" not in report


@pytest.mark.parametrize(
    ("response", "label"),
    [
        (httpx.Response(503), "HTTP 503"),
        (httpx.ReadTimeout("server timed out"), "ReadTimeout"),
        (httpx.Response(200, text="<error>"), "响应 JSON 无效"),
        (_ok({}), "响应不是有效的记录列表"),
    ],
)
def test_daily_labels_mail_failure_and_keeps_independent_candidate_sections(
    response, label
):
    report, failed, _ = _report(
        messages=response, candidates={"applied": httpx.Response(403)}
    )

    assert failed
    assert f"无法确定今日邮件数量（{label}）" in report
    assert "今日没有新邮件" not in report
    assert "无法获取此状态的候选（HTTP 403）" in report
    assert "待审核候选（0 条）" in report


def test_daily_discloses_api_and_display_limits_and_analysis_backlog():
    last_candidate_id = str(uuid4())
    report, failed, _ = _report(
        messages=[
            {"subject": f"邮件-{i}", "received_at": "2026-12-13T16:10:00Z"}
            for i in range(200)
        ],
        candidates={
            "proposed": [
                {"status": "proposed", "candidate_id": str(uuid4())} for _ in range(199)
            ]
            + [{"status": "proposed", "candidate_id": last_candidate_id}],
        },
        cycles=[
            {
                "sync_result": {
                    "fetched_count": 10,
                    "analysis_pending_count": 12,
                    "analysis_retry_count": 1,
                    "analysis_review_count": 2,
                    "observed_pending_count": 12,
                    "analysis_oldest_pending_at": "2026-12-13T10:00:00Z",
                },
            }
        ],
    )

    assert not failed
    assert "今日已同步邮件（已取得 200 封）" in report
    assert "邮件接口返回上限为 200 封" in report
    assert "仅展示最近 20 封" in report
    assert ">邮件-19<" in report and ">邮件-20<" not in report
    assert "待审核候选（已取得 200 条）" in report
    assert "此状态的候选接口返回上限为 200 条" in report
    assert f"--candidate {last_candidate_id} --reject" in report
    assert "本轮同步覆盖未确认" in report
    assert "待分析 12 封，其中待重试 1 封，待人工处理 2 封" in report
    assert "最早待处理时间 2026-12-13T10:00:00Z" in report


def test_daily_failed_connection_does_not_stop_other_connections_or_claim_no_mail():
    connections = [str(uuid4()), str(uuid4())]
    report, failed, run_connections = _report(
        messages=[],
        connections=connections,
        cycles=[{"status": "failed", "analyzed_message_ids": ["message-1"]}, {}],
    )

    assert failed
    assert run_connections == connections
    assert f"{connections[0]}：failed，已分析 1 封" in report
    assert f"{connections[1]}：completed，已分析 0 封" in report
    assert "同步或分析覆盖未确认" in report
    assert "今日没有新邮件" not in report
