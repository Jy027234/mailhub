"""Read tools use only these synthetic local snapshots, with no IMAP or writes."""

import json
from types import SimpleNamespace

import pytest

from local_host.frontdesk_reads import WorkspaceReads
from local_host.mail_index import Document, mail_key, snapshot_key
from local_host.mail_outbox import MailOutbox
from local_host.mailbox_view import MailboxIndex
from local_host.project_tracking import ProjectTracker, discovery_key
from local_host.screening_mail import _parsed_cache_key
from local_host.screening_store import cache_identity

ACCOUNT = dict(
    credential_ref="test-ref",
    workspace_ref="workspace-a",
    email_address="me@example.test",
    imap_host="imap.example.test",
    imap_port=993,
    cache_scope="endpoint-a",
    folders=[dict(name="INBOX", folder_ref="INBOX")],
)
SOURCE = ("INBOX", "77", 123)
KEY = mail_key(ACCOUNT, SOURCE)


@pytest.fixture()
def workspace():
    config = {"account": ACCOUNT}
    parsed = dict(
        body_text="背景 " * 90
        + "预算 42 contact@example.test 13812345678\nFrom: quoted_history",
        sender="contact_only@example.test",
        attachments=[
            dict(
                name="方案.pdf",
                text="前文 " * 80 + "里程碑 九月 https://private.test",
                status="ok",
            )
        ],
    )
    cache = {_parsed_cache_key(cache_identity(ACCOUNT), *SOURCE): parsed}
    store = SimpleNamespace(config=config.get, cached=cache.get)
    service = SimpleNamespace(store=store)
    index = MailboxIndex(service)
    index.account = ACCOUNT
    index.rows = [
        dict(
            id=KEY,
            subject="试点",
            date="2026-08-23T02:00:00+00:00",
            address="contact_only@example.test",
        )
    ]
    index.sources = {KEY: SOURCE}
    index.documents = {KEY: Document.from_message(service, parsed)}
    config[snapshot_key(ACCOUNT)] = dict(rows=index.rows, sources=index.sources)
    chat = SimpleNamespace(
        service=service,
        mailbox=index,
        personal=SimpleNamespace(tracker=ProjectTracker(service)),
        mail=SimpleNamespace(outbox=MailOutbox(service)),
    )
    return WorkspaceReads(chat), config


@pytest.mark.parametrize("cold", [False, True])
def test_local_search_link_and_matching_excerpts(workspace, cold):
    reads, _ = workspace
    if cold:
        reads.chat.mailbox = MailboxIndex(reads.chat.service)
    (body,) = reads.read("search", "预算")["results"]
    assert body["date"] == "2026-08-23" and body["direction"] == "收件"
    assert "预算 42" in body["snippet"] and body["match"] == "正文"
    (file,) = reads.read("search", "里程碑")["results"]
    assert "里程碑 九月" in file["snippet"] and file["attachment"] == "方案.pdf"
    assert reads.read("search", "PDF")["results"][0]["match"] == "附件名"
    assert body["number"] == file["number"] == 1
    assert reads.links == [dict(origin="mailbox", id=KEY, subject="试点", number=1)]
    for hidden in (KEY, "private.test", "@", "13812345678", "quoted_history"):
        assert hidden not in str([body, file])
    for q in ("", "contact_only", "contact@example.test", "quoted_history"):
        assert not reads.read("search", q)["results"]


def test_numbered_original_is_local_scoped_and_screened(workspace):
    reads, config = workspace
    with pytest.raises(LookupError):
        reads.original(1)
    number = reads.read("search", "试点")["results"][0]["number"]
    body = reads.original(number)
    assert "预算 42" in body["text"] and body["attachments"][0]["part"] == 1
    file = reads.original(number, part=1)
    assert "里程碑 九月" in file["text"]
    for hidden in (KEY, "private.test", "@", "13812345678", "quoted_history"):
        assert hidden not in str([body, file])
    with pytest.raises(LookupError):
        reads.original(number, part=2)
    reads.chat.mailbox.sources[KEY] = ("INBOX", "78", 123)
    with pytest.raises(PermissionError):
        reads.original(number)
    config["account"] = {}
    with pytest.raises(LookupError):
        reads.original(number)


def test_latest_complete_body_and_inflight_source_change(workspace, monkeypatch):
    reads, _ = workspace
    hit = reads.read("search", "试点")["results"][0]
    assert hit["visible_body_complete"] and "预算 42" in hit["body_excerpt"]
    assert "quoted_history" not in hit["body_excerpt"]
    original = reads._parsed

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        reads.chat.mailbox.sources.clear()
        return result

    monkeypatch.setattr(reads, "_parsed", changed)
    with pytest.raises(PermissionError):
        reads.original(hit["number"])


def test_uncached_parse_and_readable_pages_without_imap_or_write(workspace):
    import base64
    from email.message import EmailMessage
    from local_host.screening_mail import _raw_cache_key

    reads, _ = workspace
    msg = EmailMessage()
    msg.set_content("确认交货\n" + "Item   quantity\n" * 340 + "Pumps   783")
    opaque = "1e6c0c06_" * 5
    msg.add_attachment("Please confirm shipping on Monday", filename=opaque + ".txt")
    msg.add_attachment("never disclose this", filename="password.txt")
    msg.add_attachment("api_key=secret", filename="item.txt")
    cache = {
        _raw_cache_key(cache_identity(ACCOUNT), *SOURCE): {
            "raw_base64": base64.b64encode(msg.as_bytes()).decode()
        }
    }
    reads.store.cached = cache.get
    reads.chat.mailbox.documents.clear()
    hit = reads.read("search", "Pumps")
    assert hit["matched"] == 1
    num = hit["results"][0]["number"]
    first = reads.original(num)
    assert first["has_more"] and len(json.dumps(first, ensure_ascii=False)) < 6000
    last = reads.original(num, offset=first["next_offset"])
    assert not last["has_more"]
    assert first["text"] + last["text"] == msg.get_body().get_content().strip()
    assert reads.read("search", "Monday")["matched"] == 1
    assert opaque not in str(first)
    assert "Monday" in reads.original(num, part=1)["text"]
    assert not reads.original(num, part=2)["text"]
    assert not reads.original(num, part=3)["text"]
    assert len(cache) == 1


def test_recheck_draft_project_and_source_after_write(workspace, monkeypatch):
    from unittest.mock import Mock
    from local_host import frontdesk_reads

    reads, config = workspace
    reads.draft_project = "ABC 试点"
    group = dict(
        name=reads.draft_project,
        status="待核对",
        tasks=[dict(text="确认交期")],
        sources=[dict(id="s", subject="项目进展")],
    )
    ref = dict(folder="INBOX", validity="77", uid=123)
    config[discovery_key(ACCOUNT)] = dict(
        report=dict(groups=[group]), sources={"s": ref}
    )
    build = Mock(wraps=frontdesk_reads._pending_digest)
    monkeypatch.setattr(frontdesk_reads, "_pending_digest", build)
    first = reads.read("project", reads.draft_project)
    assert first["results"][0]["evidence"][0]["number"] == 1
    assert reads.read("project", "ABC") == first
    assert not reads.read("project", "ABC 其他任务")["results"]
    assert build.call_count == 1
    group["status"] = "已经核对"
    assert reads.read("project", "ABC")["results"][0]["status"] == "已经核对"
    ref["validity"] = "old"
    assert "number" not in reads.read("project", "ABC")["results"][0]["evidence"][0]
    assert build.call_count == 3
    config["account"] = {}
    assert not reads.read("project", "ABC")["results"]


def test_project_task_and_verified_mail_source(workspace):
    reads, config = workspace
    group = dict(
        name="试点",
        status="待交付",
        summary="已确认时间",
        tasks=[
            dict(text="确认报价", source="internal", due="2026-09-01", estimated=True),
            dict(text="其他任务"),
            dict(text="确认报价 密码：1234"),
        ],
        sources=[
            dict(id="internal", subject="试点", quote="请确认报价", at="2026-08-23")
        ],
    )
    config[discovery_key(ACCOUNT)] = dict(
        report=dict(groups=[group]),
        sources={"internal": dict(folder="INBOX", validity="77", uid=123)},
    )
    (project,) = reads.read("project", "确认报价")["results"]
    assert project["tasks"] == [
        dict(text="确认报价", done=False, due="2026-09-01", estimated=True)
    ]
    assert project["status"] == "待交付"
    (evidence,) = project["evidence"]
    assert evidence["quote"] == "请确认报价" and evidence["number"] == 1
    assert "internal" not in str(project) and reads.links[0]["id"] == KEY
    config[discovery_key(ACCOUNT)]["sources"]["internal"]["validity"] = "old"
    assert "number" not in reads.read("project", "试点")["results"][0]["evidence"][0]


def test_outbox_ownership_and_status_only(workspace):
    reads, _ = workspace
    outbox = reads.chat.mail.outbox
    record = outbox._new_record(
        kind="compose",
        account=ACCOUNT,
        to=["to@example.test"],
        subject="试点",
        body_text="private_details",
        source_job_id=None,
        source_result_ids=[],
        items=[],
    )
    reads.store.outbox_iter = lambda: iter(
        [
            record,
            dict(record, status="sent"),
            dict(record, account_scope="other"),
            dict(record, subject="工资单"),
        ]
    )
    rows = reads.read("outbox", "")["results"]
    assert [r["status"] for r in rows] == ["draft", "sent"]
    assert all(set(r) == {"subject", "status", "date"} for r in rows)
    assert not reads.read("outbox", "private_details")["results"]
    assert not reads.read("outbox", "to@example.test")["results"]


@pytest.mark.parametrize(
    "subject",
    ["工资单", "口令", "API_KEY=abcd", "简历", "token: x", "4111111111111111"],
)
def test_protected_subject_suppresses_mail_and_link(workspace, subject):
    reads, _ = workspace
    reads.chat.mailbox.rows[0]["subject"] = subject
    assert not reads.read("search", "预算")["results"]
    assert not reads.links


def test_account_change_during_read_discards_data(workspace):
    reads, config = workspace

    def changed(_):
        config["account"] = dict(ACCOUNT, workspace_ref="workspace-b")
        return dict(body_text="试点")

    reads.store.cached = changed
    assert not reads.read("search", "试点")["results"]
    assert not reads.links
    for kind in ("search", "outbox", "project"):
        assert "切换" in reads.read(kind, "试点")["coverage"]


def test_size_cap_keeps_only_returned_sources(workspace):
    reads, _ = workspace
    index = reads.chat.mailbox
    for uid in range(20):
        source = ("INBOX", "77", uid)
        key = mail_key(ACCOUNT, source)
        index.rows.append(dict(id=key, subject="试点" + '"' * 160))
        index.sources[key] = source
    result = reads.read("search", "试点")
    assert len(json.dumps(result, ensure_ascii=False)) <= 3500
    assert 1 < len(result["results"]) == len(reads.links) <= 8


def test_protected_body_and_file_cannot_supply_excerpt(workspace):
    reads, _ = workspace
    reads.store.cached = lambda key: dict(
        body_text="预算 OTP 123456",
        attachments=[
            dict(name="里程碑 密钥 abcdef", text="里程碑"),
            dict(name="附件.pdf", text="里程碑 verification code 112233"),
        ],
    )
    assert not reads.read("search", "预算")["results"]
    assert not reads.read("search", "里程碑")["results"]
    assert not reads.links


def test_forged_source_is_not_a_mail_link(workspace):
    reads, _ = workspace
    reads.chat.mailbox.sources[KEY] = ("INBOX", "invalid", 123)
    assert not reads.read("search", "试点")["results"]
    assert not reads.links
