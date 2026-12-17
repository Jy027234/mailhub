"""Exercise the hosted boundary and original outbox using a synthetic mailbox."""

from contextlib import asynccontextmanager

import httpx
import pytest

import workbuddy as wb
from runtimes import Workspaces
from server import build_app
import test_server
from test_server import GRANTS, ORIGIN, headers

boundary = test_server.boundary
pytestmark = pytest.mark.asyncio
ROOT = "/api/workspace/workbuddy/"
MANAGE = ROOT + "devices"
CALL = ROOT + "device/"
MAIL = "mail.read"
PROJECTS = "projects.read"
DRAFT = "drafts.create"
SEND = "send.request"
OWNER = ("aa", "1")
ACCOUNT = dict(
    email_address="test@example.test",
    imap_host="example.test",
    imap_port=993,
    credential_ref="demo",
)
MESSAGE = dict(
    request_id="example1", subject="Demo", to=["a@example.test"], body_text="Test"
)


@asynccontextmanager
async def client(boundary, scopes=(MAIL, PROJECTS)):
    auth, pool, app = boundary
    h = headers(auth, "aa:1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN
    ) as http:
        try:
            async with pool.lease(OWNER) as local:
                local.state.resume_screening.store.set_config("account", ACCOUNT)
            result = await http.post(
                MANAGE, json=dict(name="Desk", scopes=list(scopes)), headers=h
            )
            assert result.status_code == 200
            issued = result.json()
            device = {
                "Authorization": "Bearer " + issued["token"],
                "X-MailHub-Client": "workbuddy",
            }
            yield http, h, device, MANAGE + "/" + issued["device"]["id"]
        finally:
            await pool.close()


async def test_identity_and_scopes(boundary):
    auth, pool, _ = boundary
    async with client(boundary, [MAIL]) as (http, h, d, url):
        token = d["Authorization"].split()[1]
        assert token.encode() not in pool.registry.read_bytes()
        assert token not in (await http.get(MANAGE, headers=h)).text
        for sid in ["aa:2", "bb:1"]:
            other = headers(auth, sid)
            assert not (await http.get(MANAGE, headers=other)).json()["devices"]
            assert (
                await http.post(
                    url, json=dict(action="revoke", revision=1), headers=other
                )
            ).status_code == 409
        for extra in ("Cookie", "Origin", "X-MailHub-Session"):
            assert (
                await http.post(
                    CALL + "status", json={}, headers={**d, extra: h[extra]}
                )
            ).status_code == 401
        assert (await http.get("/api/workspace/status", headers=d)).status_code == 403
        assert (await http.get(MANAGE, headers=d)).status_code == 403
        assert (await http.post(CALL + "tasks", json={}, headers=d)).status_code == 403
        assert (
            await http.post(CALL + "search", json=dict(limit=True), headers=d)
        ).status_code == 422
        assert (
            await http.post(CALL + "search", json=dict(path="/admin"), headers=d)
        ).status_code == 422
        for scopes, status in [
            ([MAIL, SEND], 422),
            ([], 422),
            (["*"], 422),
            ([DRAFT, SEND], 403),
        ]:
            response = await http.post(
                url, json=dict(action="update", revision=1, scopes=scopes), headers=h
            )
            assert response.status_code == status
        auth.core.enabled = False
        assert (await http.post(CALL + "status", json={}, headers=d)).status_code == 403
        auth.core.enabled = True
        store = pool.running[OWNER].app.state.resume_screening.store
        store.set_config("account", {**ACCOUNT, "credential_ref": "new"})
        assert (await http.post(CALL + "status", json={}, headers=d)).status_code == 401
        assert not (await http.get(MANAGE, headers=h)).json()["devices"]


async def test_survives_logout_restart_and_bounded_renewal(
    boundary, monkeypatch, tmp_path
):
    auth, pool, _ = boundary
    start = wb.now()
    stamp = start
    monkeypatch.setattr(wb, "now", lambda: stamp)
    async with client(boundary) as (http, h, d, url):
        assert (
            await http.post("/v1/auth/logout", json={}, headers=h)
        ).status_code == 204
    assert not pool.grants()
    new = Workspaces(auth, pool.folder, pool.secret, {}, pool.connections)
    app = build_app(auth, new, tmp_path / "web")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN
    ) as http:
        try:
            for day in (25, 50, 75):
                stamp = start + day * 86400
                row = (await http.post(CALL + "status", json={}, headers=d)).json()[
                    "device"
                ]
                assert row["expires_at"] == min(start + wb.LIFETIME, stamp + wb.IDLE)
                assert row["last_used_at"] == stamp
            stamp = start + wb.LIFETIME
            assert (
                await http.post(CALL + "status", json={}, headers=d)
            ).status_code == 401
        finally:
            await new.close()


async def test_renewal_revision_and_revoke(boundary, monkeypatch):
    stamp = wb.now()
    monkeypatch.setattr(wb, "now", lambda: stamp)
    async with client(boundary) as (http, h, d, url):
        stamp += 1000
        change = dict(action="renew", revision=1)
        r = await http.post(url, json=change, headers=h)
        assert r.json()["devices"][0]["renew_until"] == stamp + wb.LIFETIME
        assert (await http.post(url, json=change, headers=h)).status_code == 409
        stamp += wb.IDLE
        assert (
            await http.post(url, json=dict(action="renew", revision=2), headers=h)
        ).status_code == 409
        assert (await http.post(CALL + "status", json={}, headers=d)).status_code == 401
        assert not (
            await http.post(url, json=dict(action="revoke", revision=2), headers=h)
        ).json()["devices"]


async def test_queries_use_original_routes_and_limit_data(boundary, monkeypatch):
    from local_host.mailbox_view import MailboxIndex

    def listing(self, query):
        assert not query.refresh
        return dict(
            total=3,
            matched=3,
            index={"indexed": 2},
            items=[dict(subject="Demo", date="today", body="private")] * 3,
        )

    monkeypatch.setattr(MailboxIndex, "listing", listing)
    async with client(boundary) as (http, h, d, url):
        result = await http.post(CALL + "search", json={"limit": 1}, headers=d)
        assert result.json()["items"] == [{"subject": "Demo", "date": "today"}]
        assert result.json()["visible"] == 3 and result.json()["indexed"] == 2
        for action in ("projects", "tasks"):
            result = await http.post(CALL + action, json={"query": "demo"}, headers=d)
            assert result.status_code == 200
            assert result.json()["items"] == []


async def test_project_name_handles_separators():
    groups = [{"name": "ACME · EASA Part-145", "tasks": [{"text": "核实"}]}]
    for tasks in (True, False):
        result = wb.project_results(
            {"discovery": {"groups": groups}}, "ACME EASA", 1, tasks
        )
        assert result["matched"] == 1


async def test_inflight_revocation(boundary, monkeypatch):
    async with client(boundary) as (http, h, d, url):

        async def revoke_during_read(*args):
            response = await http.post(
                url, json=dict(action="revoke", revision=1), headers=h
            )
            assert response.status_code == 200
            return {"items": ["private"]}

        monkeypatch.setattr(wb, "read", revoke_during_read)
        result = await http.post(CALL + "search", json={}, headers=d)
        assert result.status_code == 401 and "private" not in result.text


async def test_device_only_creates_reviewable_drafts(boundary, monkeypatch):
    auth, pool, _ = boundary
    # Core checks mail.read + mail.connect on delegation, browser also has mail.execute.
    original = auth.core.request_json

    async def delegated(*args, **kwargs):
        return {**await original(*args, **kwargs), "permissions": list(GRANTS)}

    monkeypatch.setattr(auth.core, "request_json", delegated)
    auth.core.permissions = (*GRANTS, "mail.execute")
    async with client(boundary) as (http, h, d, url):

        async def submit(**changes):
            return await http.post(
                CALL + "request-send", headers=d, json={**MESSAGE, **changes}
            )

        assert (await submit()).status_code == 403
        assert (
            await http.post(
                url,
                json=dict(action="update", revision=1, scopes=[DRAFT, SEND]),
                headers=h,
            )
        ).status_code == 200
        first = (await submit()).json()
        assert first["requires_confirmation"] and first["status"] == "draft"
        assert (await submit()).json() == first
        assert (await submit(subject="changed")).status_code == 409
        outbox = pool.running[OWNER].app.state.mail_outbox.list()
        assert len(outbox) == 1 and outbox[0]["workbuddy_request"] == "request_send"
        assert (
            await http.post(CALL + "send", json=MESSAGE, headers=d)
        ).status_code == 404
        assert (await http.post(CALL + "disconnect", json={}, headers=d)).json() == {
            "connected": False
        }
        assert (await submit()).status_code == 401
