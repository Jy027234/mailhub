"""Synthetic Frontdesk search, pagination and project evidence regressions."""

import json

import pytest

from local_host.mail_index import Document, mail_key, matches
from local_host.project_tracking import discovery_key
from test_frontdesk_reads import ACCOUNT, KEY, workspace  # noqa: F401


def _payload(result):
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True)
    assert len(payload) <= 6000
    if "total_projects" not in result:
        assert len(payload.encode()) <= 6500
    assert KEY not in payload and "@" not in payload
    return payload


@pytest.mark.parametrize("cold", [True, False])
def test_all_terms_must_be_supported_by_same_safe_message(workspace, cold):  # noqa: F811
    reads, _ = workspace
    index = reads.chat.mailbox
    index.rows[0].update(name="林小北", subject="ACME · 月报")
    parsed = dict(
        sender="林小北 <private_from@example.test>",
        to="张三 <private_to@example.test>",
        cc="李四 <private_cc@example.test>",
        body_text="本月预算 42，电话 13812345678\nFrom: 旧合同",
        attachments=[
            dict(name="证据.pdf", text="EASA 确认编号 PN-1234", status="ok"),
            dict(name="保密文件.pdf", text="隐私资料", status="ok"),
        ],
    )
    reads.store.cached = lambda _: parsed
    index.documents[KEY] = Document.from_message(reads.chat.service, parsed)
    # The mailbox listing and the WorkBuddy read API use this same index.
    assert matches(index.rows, index.documents, "林小北 easa")[0]["id"] == KEY
    assert not matches(index.rows, index.documents, "林小北 faa")
    if cold:
        reads.chat.mailbox = None
    for query in ("林小北 EASA", "ACME easa", "ACME · EASA项目", "林小北EASA"):
        result = reads.read("search", query)
        (row,) = result["results"]
        assert row["number"] == 1 and row["attachment"] == "证据.pdf"
        assert "EASA" in row["snippet"]
        assert "private_" not in _payload(result)
    result = reads.read("search", "林小北 张三 李四 ACME 预算 证据 PN-1234 2026-08-23")
    (row,) = result["results"]
    for label in (
        "发件人",
        "收件人",
        "抄送人",
        "主题",
        "日期",
        "正文",
        "附件名",
        "附件正文",
    ):
        assert label in row["match"]
    assert "13812345678" not in _payload(result)
    assert reads.read("search", "ACME 2026-08")["matched"] == 1
    for query in (
        "PN-123",
        "PN-12345",
        "ACME 2026-08-24",
        "林小北 旧合同",
        "private_cc",
        "private_to",
        "EASA 隐私资料",
        "ACME 13812345678",
    ):
        result = reads.read("search", query)
        assert not result["results"] and result["matched"] == 0
        assert result["hint"] and "未实时同步" in result["coverage"]
    assert len(reads.links) == 1


def test_latest_uses_mail_time_across_timezones(workspace):  # noqa: F811
    reads, _ = workspace
    index = reads.chat.mailbox
    source = ("INBOX", "77", 2)
    key = mail_key(ACCOUNT, source)
    index.rows.append(
        dict(id=key, subject="试点新邮件", date="2026-08-22T21:00:00-07:00")
    )
    index.sources[key] = source
    row = reads.read("search", "试点")["results"][0]
    assert row["at"] == "2026-08-23T12:00:00+08:00"
    assert reads.links[0]["id"] == key


def test_search_pages_link_only_visible_hits_and_keep_numbers(workspace):  # noqa: F811
    reads, _ = workspace
    index = reads.chat.mailbox
    for uid in range(1, 260):
        source = ("INBOX", "77", uid + 1000)
        key = mail_key(ACCOUNT, source)
        index.rows.append(dict(id=key, subject=f"试点 {uid}"))
        index.sources[key] = source
    first = reads.read("search", "试点")
    _payload(first)
    assert first["matched"] == 260 and first["has_more"]
    assert first["next_offset"] == len(first["results"]) == len(reads.links)
    second = reads.read("search", "试点", offset=first["next_offset"])
    assert second["results"][0]["number"] == first["next_offset"] + 1
    assert reads.read("search", "试点") == first
    last = reads.read("search", "试点", offset=259)
    assert not last["has_more"] and last["results"][0]["subject"] == "试点 259"
    assert not reads.read("search", "试点", offset=-1)["results"]


def test_union_uses_all_matches_across_pages_and_resets_on_switch(workspace):  # noqa: F811
    reads, config = workspace
    index = reads.chat.mailbox
    for uid in range(27):
        source = ("INBOX", "77", uid)
        key = mail_key(ACCOUNT, source)
        index.rows.append(
            dict(
                id=key, subject=("甲" if uid < 19 else "") + ("乙" if uid >= 17 else "")
            )
        )
        index.sources[key] = source
    first = reads.read("search", "甲")
    assert first["matched"] == 19 and "cross_search_union" not in first
    assert "cross_search_union" not in reads.read("search", "甲", offset=8)
    for offset in [0, 8]:
        second = reads.read("search", "乙", offset=offset)
        _payload(second)
        assert second["matched"] == 10 and second["overlap_previous"] == 2
        assert second["cross_search_union"] == 27
    third = reads.read("search", "试点")
    assert third["cross_search_union"] == 28 and third["overlap_previous"] == 0
    config["account"] = dict(ACCOUNT, workspace_ref="other")
    assert not reads.read("search", "甲")["results"]
    config["account"] = ACCOUNT
    assert "cross_search_union" not in reads.read("search", "乙")


def test_project_rollup_and_paged_evidence(workspace):  # noqa: F811
    reads, config = workspace
    groups = [
        dict(
            name=f"客户{i} · 验收",
            latest="2026-12-12",
            status="待确认",
            summary="答复延期",
            tasks=[dict(text="核实", done=k == 0) for k in range(i + 1)],
        )
        for i in range(1, 7)
    ]
    groups.append(
        dict(
            name="ACME · EASA认证",
            status="待初审",
            latest="2026-12-16",
            summary="资料已收，尚未批准",
            tasks=[
                dict(
                    text=f"核对材料 {i}",
                    source=f"internal-{i}",
                    due="2026-12-19",
                    estimated=True,
                    quote="请于三日内核对",
                )
                for i in range(26)
            ],
            sources=[
                dict(
                    id=f"internal-{i}",
                    at="2026-12-16",
                    subject=f"通知 {i}",
                    quote="材料已收到",
                    progress="等待审核" + "核实" * 15,
                )
                for i in range(26)
            ],
        )
    )
    config[discovery_key(ACCOUNT)] = dict(
        report=dict(groups=groups),
        sources={"internal-0": dict(folder="INBOX", validity="77", uid=123)},
    )
    rollup = reads.read("project", "")
    _payload(rollup)
    assert rollup["total_projects"] == rollup["matched_projects"] == 7
    assert rollup["open_tasks"] == 47 and not rollup["has_more"]
    assert [row["open_tasks"] for row in rollup["results"]] == [1, 2, 3, 4, 5, 6, 26]
    assert rollup["results"][-1]["status"] == "待初审"
    assert (
        rollup["estimated_due_tasks"]
        == rollup["results"][-1]["estimated_due_tasks"]
        == 26
    )
    tasks, evidence, offset = [], [], 0
    while True:
        result = reads.read("project", "ACME EASA 认证项目", offset=offset)
        assert result["matched_projects"] == 1
        assert "internal-" not in _payload(result)
        if not offset:
            first = result["results"][0]
            assert first["pending_digest"][-1] == "估算2026-12-19 核对材料 25"
            assert len(first["pending_digest"]) == 26 and not first["pending_truncated"]
        for row in result["results"]:
            tasks.extend(row["tasks"])
            evidence.extend(row["evidence"])
        if not result["has_more"]:
            break
        assert result["next_offset"] > offset
        offset = result["next_offset"]
    assert offset > 0 and len(tasks) == len(evidence) == 26
    assert tasks[0]["estimated"] and tasks[0]["due"] == "2026-12-19"
    assert tasks[0]["quote"] == "请于三日内核对"
    assert evidence[0]["number"] == 1 and "等待审核" in evidence[0]["progress"]
    assert len(reads.links) == 1
    by_term = reads.read("project", "ACME 核对材料 25")
    assert by_term["results"][0]["tasks"] == [tasks[-1]]
    assert by_term["results"][0]["evidence"] == [evidence[-1]]


def test_digest_keeps_explicit_dates_counts_duplicates_and_marks_omissions(workspace):  # noqa: F811
    reads, config = workspace
    tasks = [
        dict(text="申请复核", due="2026-12-18"),
        dict(text="申请复核", due="2026-12-18"),
        dict(text="已结束", due="2026-12-17", done=True),
        dict(text="密码：1234"),
        dict(text="请确认" * 50),
    ]
    config[discovery_key(ACCOUNT)] = dict(
        report=dict(groups=[dict(name="确认", tasks=tasks)])
    )
    result = reads.read("project", "确认")
    assert "密码" not in _payload(result)
    assert result["explicit_due_tasks"] == 2 and result["open_tasks"] == 4
    (row,) = result["results"]
    assert row["pending_truncated"] and len(row["pending_digest"]) == 2
    assert row["pending_digest"][0] == "明确2026-12-18 申请复核 ×2"
    assert row["pending_digest"][1].endswith("…")
