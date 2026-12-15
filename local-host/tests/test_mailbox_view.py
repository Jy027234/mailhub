from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from local_host.mailbox_view import ListQuery, MailboxIndex
from local_host.resume_screening import cache_key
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
