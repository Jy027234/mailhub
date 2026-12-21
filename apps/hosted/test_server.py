import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from zhiziagent_core_sdk import PlatformPrincipal

from browser_auth import BrowserSessions, Session
from runtimes import Runtime, Workspaces
from server import build_app

ORIGIN = "https://mail.example.test"
GRANTS = ("mail.read", "mail.connect")


class Core:
    permissions = GRANTS
    enabled = True

    async def introspect_user(self, token):
        tid, uid = token.split(":")
        return PlatformPrincipal(
            uid, tid, "member", self.permissions, ("mailhub",) if self.enabled else ()
        )

    async def request_json(self, method, path, *, headers, json):
        assert method == "POST" and path == "/integration-connections/test/mailhub-access"
        assert headers["Authorization"] == "Bearer service"
        if not self.enabled:
            return {}
        return dict(
            user_id=json["subject_user_id"],
            tenant_id=json["subject_tenant_id"],
            product_id="mailhub",
            permissions=list(self.permissions),
        )


@pytest.fixture
def boundary(tmp_path):
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<html><head></head></html>", encoding="utf8")
    auth = BrowserSessions(Core(), frozenset({"aa", "bb"}), ORIGIN)
    for sid in ("aa:1", "aa:2", "bb:1"):
        tid, uid = sid.split(":")
        auth.sessions[sid] = Session(sid, uid, tid, time.monotonic() + 300)
    pool = Workspaces(
        auth,
        tmp_path / "isolated",
        b"x" * 32,
        {},
        {"aa": {"connection_id": "test", "service_token": "service"}},
    )
    return auth, pool, build_app(auth, pool, web)


def headers(auth, sid):
    return {
        "Origin": ORIGIN,
        "X-MailHub-Client": "workspace",
        "X-MailHub-Session": auth.sessions[sid].key,
        "Cookie": "__Host-mailhub=" + sid,
    }


@pytest.mark.asyncio
async def test_optional_integrations_follow_workspace_not_process(boundary, monkeypatch):
    from local_host.workday_automation import channels
    from local_host.config import integration

    auth, pool, app = boundary
    monkeypatch.setenv("MAILHUB_DINGTALK_TOKEN", "desktop")
    pool.integrations["aa", "1"] = {
        "MAILHUB_WECOM_TOKEN": "team-one",
        "MAILHUB_RESEARCH_FEEDS": "https://news.example.com/",
    }
    try:
        async with pool.lease(("aa", "1")):
            assert channels() == ["wecom"]
            async with pool.lease(("bb", "1")):
                assert channels() == []
                assert not integration("MAILHUB_RESEARCH_FEEDS")
            assert channels() == ["wecom"]
        assert channels() == ["dingtalk"]
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_real_workspaces_are_bound_to_subject_and_tenant(boundary):
    auth, pool, app = boundary
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as http:
        try:
            url = "/api/workspace/status"
            assert (
                await http.get(url, headers={"X-MailHub-Client": "workspace"})
            ).status_code == 401
            assert (await http.get("/api/resume-screening/status")).status_code == 404
            assert (await http.post("/api/workspace/session", json={})).status_code == 404
            for sid in auth.sessions:
                h = headers(auth, sid)
                response = await http.get(url, headers=h)
                assert response.status_code == 200
                assert "set-cookie" not in response.headers
                workspace = pool.running[tuple(sid.split(":"))].app
                store = workspace.state.resume_screening.store
                assert not store.config("probe")
                store.set_config("probe", dict(value=sid))
                assert (
                    await http.post("/api/workspace/mailbox/management/enable", headers=h, json={})
                ).status_code == 403
                assert (
                    await http.post(
                        "/api/workspace/chat", headers={**h, "Origin": "https://else.test"}, json={}
                    )
                ).status_code == 403
                with pytest.raises(HTTPException, match="mail_execute_required"):
                    await workspace.state.mail_outbox.send("not-a-message", 1)
            assert len(pool.running) == 3
            h = headers(auth, "aa:1")
            assert (
                await http.get(url, headers={**h, "Cookie": "__Host-mailhub=aa:2"})
            ).status_code == 409
            auth.core.enabled = False
            assert (await http.get(url, headers=h)).status_code == 403
            await pool.cycle()
            assert not pool.running
            auth.core.enabled = True
            assert (await http.get(url, headers=h)).status_code == 200
            assert pool.running["aa", "1"].app.state.resume_screening.store.config("probe") == dict(
                value="aa:1"
            )
        finally:
            await pool.close()


@pytest.mark.asyncio
async def test_grant_is_explicit_revocable_and_core_checked_on_restart(boundary):
    auth, pool, app = boundary
    h = headers(auth, "aa:1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers=h
    ) as http:
        assert not (await http.get("/v1/offline")).json()["enabled"]
        assert (await http.post("/v1/offline", json={"enabled": True})).status_code == 403
        assert (await http.post("/v1/offline", json={"enabled": True, "persistent": True})).json()[
            "enabled"
        ]
        assert (await http.post("/v1/auth/logout", json={})).status_code == 204
        assert (await http.get("/api/workspace/status")).status_code == 401
    await pool.close()
    new = Workspaces(auth, pool.folder, pool.secret, {}, pool.connections)
    try:
        await new.cycle()
        assert set(new.running) == {("aa", "1")}
        auth.core.enabled = False
        await new.cycle()
        assert not new.running
        new.consent(("aa", "1"), False)
        auth.core.enabled = True
        await new.cycle()
        assert not new.running
    finally:
        await new.close()


@pytest.mark.asyncio
async def test_shutdown_finishes_workspace_already_closing_on_logout(boundary):
    auth, pool, app = boundary
    auth.core.aclose = AsyncMock()
    closing = asyncio.Event()
    release = asyncio.Event()
    completed = []

    class Context:
        async def __aexit__(self, *_):
            closing.set()
            await release.wait()
            completed.append("closed")

    # The poller removes a logged-out workspace before awaiting its context exit.
    pool.running["aa", "logged-out"] = Runtime(object(), Context())
    async with asyncio.timeout(3):
        async with app.router.lifespan_context(app):
            await closing.wait()
            asyncio.get_running_loop().call_soon(release.set)
    assert completed == ["closed"]
    assert not pool.running
    auth.core.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_wakes_idle_workspace_poller(boundary):
    auth, pool, app = boundary
    auth.core.aclose = AsyncMock()
    async with asyncio.timeout(3):
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
    auth.core.aclose.assert_awaited_once()
