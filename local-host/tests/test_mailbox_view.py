import asyncio
from datetime import UTC, datetime
from email.message import EmailMessage
from threading import Event
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from local_host.mailbox_view import ListQuery, MailboxIndex
from local_host.resume_screening import cache_key
from local_host.screening_mail import _cache_raw, _raw_cache_key
from local_host.workspace_search import search_local
from mailhub.connectors.imap_inventory import MessageBody
from test_screening_mail import (  # noqa: F401
    FakeReader,
    _raw_message,
    screening,
    settings,
)


async def test_every_folder_and_account_bound_original(screening, monkeypatch):  # noqa: F811
    reader = FakeReader(_raw_message())
    monkeypatch.setattr(screening, "reader", lambda _: reader)
    reader.list_folders = lambda _: [
        SimpleNamespace(name=name, folder_ref=f'"{name}"', selectable=name != "parent")
        for name in ("INBOX", "sent", "bad", "parent")
    ]

    def read(_, ref):
        if ref == '"bad"':
            raise OSError("not available")
        assert ref != '"parent"'
        inbox = ref == '"INBOX"'
        return SimpleNamespace(
            uid_validity="42",
            known_total_count=45 if inbox else 1,
            complete=not inbox,
            missing_uids=(60,) if inbox else (),
            headers=[
                SimpleNamespace(
                    uid=i,
                    date=datetime(2026, 1 if inbox else 2, 1, tzinfo=UTC),
                    subject=f"Item {i}",
                    from_name="A",
                    from_address="test@example.com",
                )
                for i in range(1, 32 if inbox else 2)
            ],
        )

    reader.read_headers = read
    screening.store.set_config(
        "coverage:" + cache_key("screening@example.test", '"INBOX"'),
        {"reported_total": 160},
    )
    index = MailboxIndex(screening)
    assert index.listing(ListQuery())["loading"]
    first = index.task
    assert index.listing(ListQuery(refresh=True))["loading"] and index.task is first
    await first
    result = index.listing(ListQuery())
    assert result["total"] == 33 and len(result["items"]) == 30
    assert [f["status"] for f in result["folders"]] == ["partial", "ready", "failed"]
    assert result["folders"][0]["name"] == "收件箱"
    assert result["folders"][0]["historical"] == 160
    assert result["folders"][0]["reported"] == 45
    second = index.listing(ListQuery(page=2))
    assert len(second["items"]) == 3
    assert not reader.calls
    key = result["items"][0]["id"]
    assert result["items"][0]["folder"] == '"sent"'
    assert index.listing(ListQuery(folder='"INBOX"', query="ExAmPlE"))["matched"] == 31
    assert index.listing(ListQuery(query="item 31"))["matched"] == 1
    assert await index.original(key) == _raw_message()
    assert reader.calls[0][:3] == ('"sent"', "42", 1)
    with pytest.raises(HTTPException):
        await index.original("unlisted")
    screening.store.set_config("account", {})
    with pytest.raises(HTTPException):
        await index.original(key)
    assert not index.rows and not index.sources
    assert len(reader.calls) == 1


def test_group_before_paging_and_expand_filtered_members(screening, monkeypatch):  # noqa: F811
    index = MailboxIndex(screening)
    monkeypatch.setattr(index, "ensure", lambda refresh: None)
    index.rows = [
        dict(
            id=str(i),
            folder="a" if i % 2 else "b",
            subject="回复： Fwd: Re[2]: 转发: Test  Item" if i % 2 else "test item",
            name=str(i),
            address="USER@test.org" if i % 2 else "user@test.org",
        )
        for i in range(501)
    ]
    index.rows += [
        dict(id=f"x{i}", folder="a", subject=str(i), name="0", address="")
        for i in range(31)
    ]
    result = index.listing(ListQuery(group_by="subject"))
    assert result["group_count"] == 32 and result["matched"] == 532
    assert len(index.listing(ListQuery(group_by="subject", page=2))["groups"]) == 2
    group = result["groups"][0]
    assert group["count"] == 501 and not group["ids"] and not group["items"]
    expanded = index.listing(
        ListQuery(group_by="subject", expanded=group["ref"], member_page=17)
    )
    assert expanded["groups"][0]["items"] == index.rows[480:501]
    filtered = index.listing(
        ListQuery(group_by="subject", folder="a", query="test", expanded=group["ref"])
    )
    assert filtered["group_count"] == 1 and filtered["matched"] == 250
    assert filtered["groups"][0]["ids"] == [str(i) for i in range(1, 501, 2)]
    sender = index.listing(ListQuery(group_by="sender"))
    assert sender["group_count"] == 32
    assert sender["groups"][0]["label"] == "user@test.org"
    selected = index.listing(
        ListQuery(group_by="sender", selected_only=[str(i) for i in range(500)])
    )
    assert len(selected["groups"][0]["ids"]) == 500


class Inventory(FakeReader):
    def __init__(self):
        message = EmailMessage()
        message["To"] = "recipient@example.test"
        message.set_content("Budget draft")
        message.add_attachment("年度计划明细", filename="Forecast.txt")
        super().__init__(message.as_bytes())
        self.headers = [
            SimpleNamespace(
                uid=i,
                subject=subject,
                from_name="Team",
                from_address="a@example.test",
                date=None,
                message_id=f"<{i}@example.test>",
                in_reply_to="<1@example.test>" if i == 2 else "",
                references=("<2@example.test>",) if i == 3 else (),
            )
            for i, subject in enumerate(
                ["Review", "回复——Reply: Review", "Forward: Review", "Review"], 1
            )
        ]
        self.batches = []
        self.fail = set()
        self.validity = "42"

    def list_folders(self, _):
        return [SimpleNamespace(folder_ref="INBOX", name="INBOX", selectable=True)]

    def read_headers(self, _, ref):
        return SimpleNamespace(
            uid_validity=self.validity,
            known_total_count=len(self.headers),
            complete=True,
            missing_uids=[],
            headers=self.headers,
        )

    def read_new_headers(self, _, ref, *, validity, registered):
        return SimpleNamespace(
            validity=self.validity,
            total=len(self.headers),
            visible=len(self.headers),
            headers=[h for h in self.headers if h.uid not in registered],
            remaining=0,
            missing=0,
        )

    def fetch_many_by_uid(self, _, folder, validity, uids):
        self.batches.append(uids)
        return [
            MessageBody(i, None, "error")
            if i in self.fail
            else MessageBody(i, self.raw)
            for i in uids
        ]


@pytest.fixture()
def inventory(screening, monkeypatch):  # noqa: F811
    monkeypatch.delenv("MAILHUB_PARSECORE_URL", raising=False)
    monkeypatch.delenv("MAILHUB_PARSECORE_PYTHON", raising=False)
    reader = Inventory()
    monkeypatch.setattr(screening, "reader", lambda _: reader)
    return reader


async def test_local_index_batch_and_offline_search(screening, inventory):  # noqa: F811
    account = screening.store.config("account")
    account.update(workspace_ref="one", cache_scope="account-one")
    screening.store.set_config("account", account)
    index = MailboxIndex(screening)
    _cache_raw(
        screening, _raw_cache_key("account-one", "INBOX", "42", 1), inventory.raw
    )
    index.ensure()
    await index.task
    await index.builder
    assert index.status()["indexed"] == 1 and not inventory.batches
    assert index.listing(ListQuery(group_by="subject"))["group_count"] == 1
    assert [
        g["count"] for g in index.listing(ListQuery(group_by="thread"))["groups"]
    ] == [1, 3]
    key = index.rows[0]["id"]
    assert (await index.message(key))["attachments"][0]["name"] == "Forecast.txt"
    inventory.fail = {2}
    result = await index.control("start")
    assert result["running"] and result["total"] == 2
    await index.builder
    assert index.status()["errors"] == 1 and index.status()["indexed"] == 3
    inventory.fail.clear()
    await index.control("start")
    await index.builder
    assert index.status()["files"] == 4 and inventory.batches == [[3, 2], [2]]
    assert index.listing(ListQuery(query="BUDGET"))["matched"] == 4
    assert index.listing(ListQuery(query="recipient@"))["matched"] == 4
    assert (
        index.listing(ListQuery(query="forecast.txt"))["items"][0]["match"]
        == "附件 · Forecast.txt"
    )
    assert await index.original(index.rows[1]["id"]) == inventory.raw
    assert len(inventory.calls) == 1
    await index.close()

    offline = MailboxIndex(screening)
    chat = SimpleNamespace(
        service=screening,
        mailbox=offline,
        conversations=SimpleNamespace(list=lambda _: []),
        projects=None,
        mail=None,
    )
    hits = search_local(chat, "计划明细")
    assert (
        len(hits) == 4 and hits[0]["origin"] == "mailbox" and hits[0]["kind"] == "附件"
    )
    assert hits[0]["id"] == key and offline.task is None
    screening.store.set_config("account", dict(account, credential_ref="rotated"))
    assert search_local(chat, "年度")[0]["id"] == key
    screening.store.set_config(
        "account",
        dict(
            account,
            imap_host="different.test",
            workspace_ref="two",
            cache_scope="account-two",
        ),
    )
    assert not search_local(chat, "年度") and not search_local(chat, "Review")
    with screening.store.connect() as db:
        for (payload,) in db.execute(
            "SELECT payload FROM screening_config UNION ALL SELECT payload FROM screening_message_cache"
        ):
            assert b"Review" not in payload and b"Forecast.txt" not in payload


async def test_selected_mail_enters_shared_cache(screening, inventory):  # noqa: F811
    index = MailboxIndex(screening)
    index.ensure()
    await index.task
    key = index.rows[0]["id"]
    parsed = await index.parse_and_cache(index.account, key, inventory.raw)
    assert "Budget" in parsed["body_text"]
    assert index.listing(ListQuery(query="年度"))["matched"] == 1
    assert await index.original(key) == inventory.raw
    assert not inventory.calls and not inventory.batches
    await index.close()


async def test_uid_reconciliation_and_cancel(screening, inventory, monkeypatch):  # noqa: F811
    index = MailboxIndex(screening)
    index.ensure()
    await index.task
    stale = index.rows[0]["id"]
    await index.message(stale)
    inventory.headers.pop()
    index.updated -= 301
    index.ensure()
    await index.task
    assert stale not in index.sources and not index.documents and len(index.rows) == 3
    inventory.validity = "84"
    before = set(index.sources)
    index.updated -= 301
    index.ensure()
    await index.task
    assert not before.intersection(index.sources)
    started = Event()
    release = Event()

    def blocked(*_):
        started.set()
        release.wait(5)
        return [MessageBody(1, inventory.raw)]

    monkeypatch.setattr(inventory, "fetch_many_by_uid", blocked)
    try:
        await index.control("start")
        assert await asyncio.to_thread(started.wait, 3)
        result = await index.control("cancel")
        assert result["cancelled"] and not result["running"]
    finally:
        release.set()
        await index.close()
    assert not index.documents


def test_cached_attachment_retry_is_time_dependent(monkeypatch):
    import time
    from local_host.mail_index import Document

    monkeypatch.setattr(time, "time", lambda: 100)
    doc = Document.from_message(
        None,
        dict(
            body_text="",
            attachments=[{"name": "f.pdf", "status": "timeout"}],
            parser_retry_after=400,
        ),
    )
    assert not doc.outdated
    monkeypatch.setattr(time, "time", lambda: 400)
    assert doc.outdated
