"""Exercise the real publication, encryption and conflict checks without a service."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from shared_projects import SharedProjects
from zhiziagent_core_sdk import PlatformPrincipal

ALICE = PlatformPrincipal("alice", "team", "member", ("mail.read",), ("mailhub",))
BOB = replace(ALICE, user_id="bob")
OTHER = replace(ALICE, tenant_id="another")
PREVIEW = {"name": "Project A", "summary": "验收进度", "todos": ["核实时间"]}
PROJECT = {
    **PREVIEW,
    "id": uuid4().hex,
    "sources": [{"message_id": str(uuid4()), "subject": "Private subject"}],
    "reminders": [{"title": "Personal deadline"}],
    "owner": "Private profile",
}


class Store:
    def __init__(self):
        self.rows = {}
        self.now = datetime(2026, 12, 16, tzinfo=UTC)
        self.lock_available = True

    @asynccontextmanager
    async def _connect(self, *, tenant_id, subject_id):
        active = [
            row
            for row in self.rows.values()
            if row.tenant_id == tenant_id and row.expires_at > self.now
        ]
        owned = [row for row in active if row.subject_id == subject_id]

        async def execute(query, params):
            sql = str(query).strip()
            assert (params["tenant_id"], params["subject_id"]) == (tenant_id, subject_id)
            assert "tenant_id = :tenant_id AND expires_at > statement_timestamp()" in sql
            if sql.startswith("SELECT share_id, subject_id"):
                return sorted(active, key=lambda row: row.expires_at, reverse=True)
            matching = [row for row in owned if row.project_key == params["project_key"]]
            if sql.startswith("SELECT share_id, expires_at"):
                prior = SimpleNamespace(**vars(matching[0])) if matching else None
                return SimpleNamespace(one_or_none=lambda: prior)
            assert sql.startswith("SELECT count(*)")
            counts = SimpleNamespace(
                total=len(active),
                owned=len(owned),
                matches=len(matching),
                expires=self.now + timedelta(days=7),
            )
            return SimpleNamespace(one=lambda: counts)

        async def scalar(query, params):
            sql = str(query)
            if sql.startswith("SELECT pg_try_advisory"):
                return self.lock_available
            sid = params["share_id"]
            row = self.rows.get(sid)
            if sql.startswith(("DELETE", "UPDATE")):
                assert "subject_id = :subject_id" in sql
                if row not in owned:
                    return None
                if sql.startswith("DELETE"):
                    del self.rows[sid]
                    return sid
                if row.expires_at != params["previous"]:
                    return None
            else:
                assert sql.startswith("INSERT") and row is None
            self.rows[sid] = SimpleNamespace(
                tenant_id=tenant_id,
                subject_id=subject_id,
                share_id=sid,
                project_key=params["project_key"],
                payload=params["payload"],
                expires_at=params["expires"],
            )
            return sid

        yield SimpleNamespace(execute=execute, scalar=scalar)

    _begin = _connect


@pytest.fixture
def projects():
    store = Store()
    return SharedProjects(store, b"s" * 32), store, AsyncMock()


@pytest.mark.asyncio
async def test_publish_exact_projection_update_expiry_and_owner_revoke(projects):
    shared, store, check = projects
    await shared.publish(ALICE, PROJECT, check)
    check.assert_awaited_once()
    (entry,) = await shared.list(ALICE)
    sid = UUID(entry["id"])
    row = store.rows[sid]
    assert sid.hex != PROJECT["id"] and PROJECT["id"] not in repr(row)
    assert b"Project A" not in row.payload
    assert entry == {
        **PREVIEW,
        "id": str(sid),
        "mine": True,
        "expires_at": "2026-12-23T00:00:00+00:00",
    }
    assert await shared.list(BOB) == [{**entry, "mine": False}]
    assert await shared.list(OTHER) == []
    for other in (OTHER, BOB):
        with pytest.raises(HTTPException, match="mailhub_share_missing"):
            await shared.revoke(other, sid, check)
    store.now += timedelta(days=1)
    await shared.publish(ALICE, {**PROJECT, "summary": "已核验"}, check)
    assert len(store.rows) == 1 and store.rows[sid].payload != row.payload
    assert await shared.list(ALICE) == [
        {**entry, "summary": "已核验", "expires_at": "2026-12-24T00:00:00+00:00"}
    ]
    store.now += timedelta(days=7)
    assert not await shared.list(ALICE) and not await shared.list(BOB)
    await shared.publish(ALICE, PROJECT, check)
    (new,) = await shared.list(ALICE)
    assert new["id"] != str(sid)
    await shared.revoke(ALICE, UUID(new["id"]), check)
    assert not await shared.list(BOB)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["tenant_id", "subject_id", "share_id", "project_key", "expires_at"]
)
async def test_ciphertext_is_bound_to_row_and_scope(projects, field):
    shared, store, check = projects
    await shared.publish(ALICE, PROJECT, check)
    (row,) = store.rows.values()
    setattr(
        row,
        field,
        {
            "tenant_id": OTHER.tenant_id,
            "subject_id": BOB.user_id,
            "share_id": uuid4(),
            "project_key": b"x" * 32,
            "expires_at": row.expires_at + timedelta(hours=1),
        }[field],
    )
    with pytest.raises(HTTPException, match="mailhub_share_unavailable"):
        await shared.list(OTHER if field == "tenant_id" else ALICE)


@pytest.mark.asyncio
async def test_limits_and_same_private_id_are_isolated_by_tenant_and_author(projects, monkeypatch):
    shared, store, check = projects
    monkeypatch.setattr("shared_projects._AUTHOR_LIMIT", 1)
    monkeypatch.setattr("shared_projects._TENANT_LIMIT", 2)
    await shared.publish(ALICE, PROJECT, check)
    with pytest.raises(HTTPException, match="mailhub_share_limit"):
        await shared.publish(ALICE, {**PROJECT, "id": uuid4().hex}, check)
    store.now += timedelta(minutes=1)
    await shared.publish(BOB, PROJECT, check)
    with pytest.raises(HTTPException, match="mailhub_share_limit"):
        await shared.publish(replace(ALICE, user_id="carol"), PROJECT, check)
    await shared.publish(OTHER, PROJECT, check)
    assert len({row.project_key for row in store.rows.values()}) == 3
    assert [row["mine"] for row in await shared.list(ALICE)] == [False, True]
    store.now += timedelta(minutes=1)
    await shared.publish(ALICE, PROJECT, check)
    assert [row["mine"] for row in await shared.list(ALICE)] == [True, False]


@pytest.mark.asyncio
async def test_pending_publish_cannot_undo_revoke_or_new_confirmation(projects):
    shared, store, check = projects
    await shared.publish(ALICE, PROJECT, check)
    (sid,) = store.rows

    async def change():
        store.now += timedelta(seconds=1)
        await shared.publish(ALICE, {**PROJECT, "summary": "新快照"}, check)

    with pytest.raises(HTTPException, match="mailhub_share_changed"):
        await shared.publish(ALICE, PROJECT, change)
    assert (await shared.list(ALICE))[0]["summary"] == "新快照"
    with pytest.raises(HTTPException, match="mailhub_share_changed"):
        await shared.publish(ALICE, PROJECT, lambda: shared.revoke(ALICE, sid, check))
    assert not store.rows
    store.lock_available = False
    with pytest.raises(HTTPException, match="mailhub_share_changed"):
        await shared.publish(ALICE, PROJECT, check)
    assert not store.rows


@pytest.mark.asyncio
async def test_permissions_recheck_and_untrusted_content(projects):
    shared, store, check = projects
    for user in (replace(ALICE, apps=()), replace(ALICE, permissions=())):
        with pytest.raises(HTTPException, match="mail_read_required"):
            await shared.list(user)
        with pytest.raises(HTTPException, match="mail_read_required"):
            await shared.publish(user, PROJECT, check)
        with pytest.raises(HTTPException, match="mail_read_required"):
            await shared.revoke(user, uuid4(), check)
    for invalid in ({"id": "bad"}, {"name": ""}, {"summary": 1}, {"todos": PROJECT["sources"]}):
        with pytest.raises(HTTPException, match="mailhub_share_invalid"):
            await shared.publish(ALICE, {**PROJECT, **invalid}, check)
    check.assert_not_awaited()
    denied = AsyncMock(side_effect=HTTPException(403, "revoked"))
    with pytest.raises(HTTPException, match="revoked"):
        await shared.publish(ALICE, PROJECT, denied)
    assert not store.rows
    await shared.publish(ALICE, PROJECT, check)
    (sid,) = store.rows
    with pytest.raises(HTTPException, match="revoked"):
        await shared.revoke(ALICE, sid, denied)
    assert sid in store.rows
