"""Synthetic mailbox snapshots. No reader, network client or write port."""

import base64
import json
from types import SimpleNamespace

import pytest

from local_host.frontdesk_reads import WorkspaceReads
from local_host.mail_index import mail_key, snapshot_key
from local_host.response_metrics import response_metrics
from local_host.screening_mail import _parsed_cache_key, _raw_cache_key


@pytest.fixture
def box():
    account = dict(
        credential_ref="local",
        workspace_ref="test",
        cache_scope="synthetic",
        email_address="me@example.test",
        imap_host="imap.example.test",
        imap_port=993,
    )
    index = SimpleNamespace(
        account=account, rows=[], sources={}, links={}, documents={}
    )
    config = {"account": account, snapshot_key(account): vars(index)}
    cache = {}
    store = SimpleNamespace(config=config.get, cached=cache.get)
    port = WorkspaceReads(
        SimpleNamespace(service=SimpleNamespace(store=store), mailbox=index)
    )

    def add(
        mid,
        *,
        parent="",
        hour=8,
        project="EASA",
        sender=None,
        body="请林小北确认材料",
        to="林小北 <lin@example.test>",
        cc="",
        raw=None,
        references=(),
        cached=True,
    ):
        uid = len(index.rows) + 1
        source = ("INBOX", "1", uid)
        key = mail_key(account, source)
        address = sender or ("lin@example.test" if parent else "ask@example.test")
        index.rows.append(
            dict(
                id=key,
                subject=project,
                name="林小北" if address.startswith("lin") else "某人",
                address=address,
                date=f"2026-12-17T{hour:02}:00:00+08:00" if hour else "",
            )
        )
        index.sources[key] = source
        index.links[key] = [mid, parent, *references]
        if cached:
            cache[_parsed_cache_key("synthetic", *source)] = dict(
                to=to,
                cc=cc,
                body_text=body,
                message_id=mid,
            )
        if raw:
            cache[_raw_cache_key("synthetic", *source)] = dict(
                raw_base64=base64.b64encode(raw).decode()
            )
        return key

    return port, add, config


def test_repeated_reminders_require_same_sender_and_direct_chain(box):
    port, add, _ = box
    add("<request>")
    add(
        "<first>",
        parent="<request>",
        hour=9,
        sender="ask@example.test",
        body="再次提醒",
    )
    add(
        "<second>",
        parent="<first>",
        hour=10,
        sender="ask@example.test",
        body="再次跟进",
    )
    add("<reply>", parent="<second>", hour=11)
    add(
        "<other>",
        parent="<first>",
        hour=12,
        sender="other@example.test",
        body="再次跟进",
    )
    add("<other-reply>", parent="<other>", hour=13)
    result = response_metrics(port, "林小北", ["EASA"])
    direct = result["results"][0]["direct"]
    assert direct["paired"] == 2 and direct["after_reminders"] == 1
    assert "@" not in str(result["subjects"])


@pytest.mark.parametrize("cold", [False, True])
def test_two_projects_direct_vs_assigned_and_citations(box, cold):
    port, add, _ = box
    q = add("<one>")
    add("<later>", parent="<one>", hour=20)
    r = add("<first>", parent="<one>", hour=9, project="主题变更")
    add("<two>", body="林小北，请回复", hour=10)
    add("<second>", parent="<two>", hour=13)
    add("<three>", project="FAA审核", body="仅供参考\nFrom: 林小北，请查收")
    add("<third>", parent="<three>", hour=12, project="FAA")
    add("<cc>", project="FAA", to="other@example.test", cc="林小北 <lin@example.test>")
    add("<mention>", project="FAA", to="other@example.test", body="转达林小北的意见")
    if cold:
        port.chat.mailbox = None
    data = response_metrics(port, "林小北", ["EASA", "FAA"])
    a, b = data["results"]
    assert a["sent"] == 2 and b["sent"] == 1
    assert a["assigned"]["paired"] == 2
    assert a["assigned"]["index_only"] == 2
    assert [a["assigned"][s + "_hours"] for s in ["median", "min", "max"]] == [2, 1, 3]
    assert a["assigned"]["evidence"] == [
        dict(status="paired", request=1, reply=2, hours=1),
        dict(status="paired", request=3, reply=4, hours=3),
    ]
    assert [link["id"] for link in port.links[:2]] == [q, r]
    assert b["direct"]["median_hours"] == 4
    assert b["assigned"]["requests"] == 0
    assert b["cc_only"] == b["mention_only"] == 1
    assert all(s not in str(data) for s in ["@", q, r, "<one>", "林小北", "材料"])


def test_raw_reply_verification_and_24h_boundary(box):
    port, add, _ = box
    for n, header in enumerate(["<q0>", "<q1>", "<wrong>", ""]):
        add(f"<q{n}>")
        raw = f"From: lin@example.test\r\nMessage-ID: <r{n}>\r\nIn-Reply-To: {header}\r\n\r\n"
        add(f"<r{n}>", parent=f"<q{n}>", raw=raw.encode())
        port.chat.mailbox.rows[-1]["date"] = f"2026-12-18T0{n}:00:00Z"
    sample = response_metrics(port, "林小北", ["EASA"])["results"][0]["assigned"]
    assert sample["paired"] == 2 and sample["index_only"] == 0
    assert sample["insufficient"] == 2
    assert sample["over_24h"] == 1 and sample["median_hours"] == 24.5


def test_mention_is_not_a_named_request(box):
    port, add, _ = box
    add("<leave>", body="林小北请假，麻烦其他同事处理")
    add("<fyi>", body="林小北负责其他项目，本次无需回复")
    add("<task>", body="林小北，请您尽快提交文件")
    item = response_metrics(port, "林小北", ["EASA"])["results"][0]
    assert item["assigned"]["requests"] == 1
    assert item["direct"]["requests"] == 2


def test_unobserved_not_inferred_from_adjacency_ancestors_or_other_sender(box):
    port, add, _ = box
    add("<q>")
    add("<r>", hour=10, parent="<other>", references=["<q>"])
    add(
        "<wrong>",
        parent="<q>",
        hour=11,
        sender="someone@example.test",
        to="me@example.test",
    )
    add("<nocache>", cached=False)
    add("<missing>", hour=None)
    add("<skew>")
    add("<earlier>", parent="<skew>", hour=7)
    add("<auto>")
    add(
        "<robot>", parent="<auto>", hour=10, raw=b"Auto-Submitted: auto-replied\r\n\r\n"
    )
    item = response_metrics(port, "林小北", ["EASA"])["results"][0]
    assert item["missing_headers"] == 1
    sample = item["assigned"]
    assert sample["requests"] == 4
    assert sample["insufficient"] == 3
    assert sample["unobserved"] == 1
    assert sample["paired"] == 0 and sample["median_hours"] is None


def test_account_switch_invalid_sources_and_ambiguous_names(box):
    port, add, config = box
    add("<one>")
    bad = add("<bad>", to="林小北 <second@example.test>")
    assert "多个地址" in response_metrics(port, "林小北", ["EASA"])["coverage"]
    port.chat.mailbox.sources[bad] = ("INBOX", "2", 1)
    assert response_metrics(port, "林小北", ["EASA"])["results"]
    assert len(port.links) == 1

    def changed(_):
        config["account"] = {}

    port.store.cached = changed
    assert not response_metrics(port, "林小北", ["EASA"])["results"]
    assert not port.links


def test_no_leaks_and_bounded_evidence(box):
    port, add, _ = box
    add("<protected>", project="EASA 工资单")
    add("<secret>", body="林小北，请提交 token: 123456")
    assert not response_metrics(port, "lin@example.test", ["EASA"])["results"]
    assert not response_metrics(port, "林小北", ["EASA"])["results"]
    projects = ["EASA", "FAA", "CAAC", "测试"]
    for project in projects:
        for body in ("林小北，请回复", "参考"):
            add("<m>", project=project, body=body, hour=None)
            add(f"<q{len(port.chat.mailbox.rows)}>", project=project, body=body)
            for _ in range(4):
                number = len(port.chat.mailbox.rows)
                mid = f"<p{number}>"
                add(mid, project=project, body=body)
                add(f"<r{number}>", project=project, parent=mid, hour=10)
    data = response_metrics(port, "林小北", projects)
    assert len(json.dumps(data, ensure_ascii=False, sort_keys=True)) < 6000
    assert all(len(row["direct"]["evidence"]) == 3 for row in data["results"])
    assert len(port.links) == 48
