"""No live workspaces or GUI required."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from mailhub_mcp import (
    CONNECT,
    DISCONNECT,
    DRAFT,
    PROJECTS,
    REQUEST_SEND,
    SEARCH,
    STATUS,
    TASKS,
    Bridge,
    DeviceStore,
    form_error,
    authorize,
)


def test_login_input():
    assert form_error("管理员", "example", "")
    assert form_error("demo@example.test", "example", "abcdef")
    assert not form_error("demo@example.test", "example", "")
    assert not form_error("+8613800000000", "example", "123456")


@pytest.mark.parametrize(
    "status,hint",
    [(401, "登录被拒"), (422, "格式"), (428, "6 位"), (429, "稍后"), (503, "服务")],
)
def test_login_failure_guidance(status, hint):
    def response(req):
        assert req.url.path == "/v1/auth/login"
        return httpx.Response(status, json={"detail": "confidential"})

    data = {"identifier": "demo@example.test", "password": "secret"}
    bridge = Bridge(
        ORIGIN,
        prompt=lambda _: data,
        store=Memory(),
        transport=httpx.MockTransport(response),
    )
    result = asyncio.run(bridge.call(CONNECT, {}))
    assert not result["connected"] and result["status"] == status
    assert hint in result["message"] and "confidential" not in str(result)
    assert not data and not bridge.store.token


def test_standalone_cancel_does_not_access_saved_login_or_network(monkeypatch):
    pytest.importorskip("tkinter")

    def cancel(origin, *, standalone, saved_login):
        assert standalone and origin == ORIGIN and saved_login
        return {}

    monkeypatch.setattr("mailhub_mcp.login_dialog", cancel)
    bridge = Bridge(
        ORIGIN, store=Memory(), transport=httpx.MockTransport(lambda _: pytest.fail())
    )
    asyncio.run(authorize(bridge, lambda: pytest.fail()))
    assert not bridge.store.token


def test_interactive_setup_reuses_existing_device_and_limits_new_grant(monkeypatch):
    pytest.importorskip("tkinter")
    store = Memory()
    prompts, messages = [], []
    device = {"scopes": ["mail.read", "projects.read"]}

    def route(req):
        if req.url.path == "/v1/auth/login":
            assert json.loads(req.content) == {
                "identifier": "a@example.test",
                "password": "example",
            }
            return httpx.Response(
                200,
                json={"enabled": True, "session_key": "session"},
                headers={"Set-Cookie": "__Host-mailhub=test; Secure; HttpOnly; Path=/"},
            )
        if req.url.path == BASE + "devices":
            assert json.loads(req.content)["scopes"] == device["scopes"]
            return httpx.Response(200, json={"token": "test", "device": device})
        if req.url.path == "/v1/auth/logout":
            return httpx.Response(204)
        assert req.url.path == BASE + "device/status"
        return httpx.Response(200, json={"device": device})

    def prompt(origin, *, standalone, saved_login):
        assert standalone and origin == ORIGIN
        prompts.append(origin)
        user, password = saved_login()
        return dict(identifier=user, password=password)

    monkeypatch.setattr("mailhub_mcp.login_dialog", prompt)
    monkeypatch.setattr(
        "tkinter.messagebox.showinfo", lambda _, msg: messages.append(msg)
    )
    monkeypatch.setattr("tkinter.messagebox.showerror", lambda *_: pytest.fail())
    for _ in range(2):
        bridge = Bridge(ORIGIN, store=store, transport=httpx.MockTransport(route))
        asyncio.run(authorize(bridge, lambda: ("a@example.test", "example")))
    assert store.token == "test" and len(messages) == 2 and prompts == [ORIGIN]


def test_official_stdio_only_offers_scoped_tools():
    pytest.importorskip("mcp")
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    script = Path(__file__).resolve().with_name("mailhub_mcp.py")
    host = script.parents[2] / "local-host"
    version = json.loads((host / "agentctl.lock.json").read_text())["version"]
    if not (host / "data/runtime" / f"agentctl-{version}").is_dir():
        pytest.skip("MailHub private SDK is not installed")

    async def scenario():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-B", str(script), "--origin", "https://test.invalid"],
        )
        async with stdio_client(params) as streams:
            async with ClientSession(*streams) as session:
                init = await session.initialize()
                assert init.server_info.version == version
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    CONNECT,
                    DISCONNECT,
                    PROJECTS,
                    TASKS,
                    SEARCH,
                    DRAFT,
                    REQUEST_SEND,
                    STATUS,
                }
                assert not (await session.list_resources()).resources
                response = await session.call_tool(PROJECTS, {})
                assert response.structured_content["connected"] is False
                denied = await session.call_tool(PROJECTS, {"tenant_id": "other"})
                assert denied.is_error

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


ORIGIN = "https://test.invalid"
BASE = "/api/workspace/workbuddy/"
WRITE = dict(
    request_id="Demo_123-456",
    to=["demo@test.invalid"],
    subject="申请",
    body_text="测试",
)


class Memory:
    token = None

    def load(self):
        return self.token

    def save(self, token):
        self.token = token

    def clear(self, token):
        if self.token == token:
            self.token = None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_dpapi_origin_binding_and_stale_clear(tmp_path, monkeypatch):
    first = DeviceStore(ORIGIN, tmp_path)
    first.save("credential-sample")
    assert DeviceStore(ORIGIN + "/", tmp_path).load() == "credential-sample"
    assert not any(b"credential-sample" in f.read_bytes() for f in tmp_path.iterdir())
    second = DeviceStore("https://elsewhere.invalid", tmp_path)
    assert second.load() is None
    second.path.write_bytes(first.path.read_bytes())
    with pytest.raises(OSError):
        second.load()
    with pytest.raises(FileExistsError):
        first.save("concurrent")
    first.clear("credential-sample")
    first.save("replacement")
    first.clear("credential-sample")
    assert first.load() == "replacement"

    def fail(*args):
        raise OSError

    first.clear("replacement")
    monkeypatch.setattr("os.replace", fail)
    with pytest.raises(OSError):
        first.save("lost")
    assert first.load() is None


@pytest.mark.parametrize("extra", [[], ["drafts.create", "send.request"]])
def test_login_logout_and_cross_process_access(extra):
    store = Memory()
    requests = []
    scopes = ["mail.read", "projects.read", *extra]
    device = dict(id="device", scopes=scopes, revision=1)

    def route(req):
        path = req.url.path
        requests.append(path)
        assert req.method == "POST"
        data = json.loads(req.content)
        if path.startswith(BASE + "device/"):
            assert req.headers["Authorization"] == "Bearer private"
            assert req.headers["X-MailHub-Client"] == "workbuddy"
            assert (
                "cookie" not in req.headers and "X-MailHub-Session" not in req.headers
            )
            action = path.split("/")[-1]
            if action == "status":
                return httpx.Response(200, json={"device": device})
            if action == "disconnect":
                return httpx.Response(200, json={"connected": False})
            assert action in ("projects", "tasks", "search")
            assert data == dict(query="申请", limit=1)
            return httpx.Response(
                200,
                json={"items": [action]},
                headers={"Set-Cookie": "ignore=this; Path=/"},
            )
        assert req.headers["Origin"] == ORIGIN and "Authorization" not in req.headers
        if path == "/v1/auth/login":
            assert data == dict(identifier="id", password="secret")
            return httpx.Response(
                200,
                json=dict(enabled=True, session_key="session"),
                headers={
                    "Set-Cookie": "__Host-mailhub=secret; Secure; HttpOnly; Path=/"
                },
            )
        assert req.headers["X-MailHub-Session"] == "session"
        assert req.headers["cookie"] == "__Host-mailhub=secret"
        if path == "/v1/auth/logout":
            return httpx.Response(204)
        assert path == BASE + "devices" and data["name"] and data["scopes"] == scopes
        return httpx.Response(201, json=dict(token="private", device=device))

    async def scenario():
        credentials = dict(identifier="id", password="secret")
        if extra:
            credentials["scopes"] = scopes
        bridge = Bridge(
            ORIGIN + "/",
            prompt=lambda _: credentials,
            transport=httpx.MockTransport(route),
            store=store,
        )
        assert not (await bridge.call(PROJECTS, {}))["connected"]
        for name, args in [
            (CONNECT, dict(password="x")),
            (CONNECT, dict(scopes=["drafts.create"])),
            (SEARCH, dict(tenant_id="other")),
            (TASKS, dict(limit=True)),
            (PROJECTS, dict(limit=11)),
            (SEARCH, dict(query="a" * 121)),
            (DRAFT, dict(WRITE, request_id="非法")),
            (REQUEST_SEND, dict(WRITE, to=[])),
            ("send", {}),
        ]:
            with pytest.raises(ValueError):
                await bridge.call(name, args)
        assert not requests
        assert await bridge.call(CONNECT, {}) == {
            "connected": True,
            "device": {"scopes": scopes},
        }
        assert not credentials
        assert requests == ["/v1/auth/login", BASE + "devices", "/v1/auth/logout"]
        other = Bridge(
            ORIGIN,
            prompt=lambda _: pytest.fail(),
            transport=httpx.MockTransport(route),
            store=store,
        )
        for tool, action in [
            (SEARCH, "search"),
            (TASKS, "tasks"),
            (PROJECTS, "projects"),
        ]:
            assert await other.call(tool, {"query": " 申请 ", "limit": 1}) == {
                "items": [action]
            }
        assert (await other.call(CONNECT, {}))["device"] == {"scopes": scopes}
        assert not (await other.call(DISCONNECT, {}))["connected"]
        assert not (await bridge.call(STATUS, {}))["connected"]
        assert requests[-1] == BASE + "device/disconnect" and store.token is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "tool,action", [(DRAFT, "draft"), (REQUEST_SEND, "request-send")]
)
def test_write_recovery_and_revocation(tool, action):
    store = Memory()
    store.save("private")
    codes = iter([403, 503, 200, 401])
    receipt = {
        "draft_id": "id",
        "status": "saved",
        "requires_confirmation": tool == REQUEST_SEND,
    }

    def route(req):
        assert req.url.path == BASE + "device/" + action
        assert json.loads(req.content) == WRITE
        code = next(codes)
        return httpx.Response(
            code, json=receipt if code == 200 else {"message": "sensitive"}
        )

    async def scenario():
        bridge = Bridge(ORIGIN, transport=httpx.MockTransport(route), store=store)
        assert (await bridge.call(tool, WRITE))["error"] == "forbidden"
        unknown = await bridge.call(tool, WRITE)
        assert (
            unknown["error"] == "unknown"
            and unknown["request_id"] == WRITE["request_id"]
        )
        assert "sensitive" not in str(unknown)
        assert await bridge.call(tool, WRITE) == receipt
        assert not (await bridge.call(tool, WRITE))["connected"]
        assert store.token is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "origin",
    ["http://host", "https://host@elsewhere", "https://host/path", "https://host?x=1"],
)
def test_origin_is_operator_supplied_https_only(origin):
    with pytest.raises(ValueError):
        Bridge(origin)


def test_cancel_and_redirect_do_not_grant_access():
    async def scenario():
        bridge = Bridge("https://test.invalid", store=Memory(), prompt=lambda _: {})
        cancelled = await bridge.call(CONNECT, {})
        assert not cancelled["connected"] and "超时" in cancelled["message"]
        assert bridge.store.token is None
        calls = []

        def redirect(req):
            calls.append(req.url.host)
            return httpx.Response(307, headers={"Location": "https://other.invalid"})

        bridge = Bridge(
            "https://test.invalid",
            store=Memory(),
            prompt=lambda _: dict(identifier="test", password="secret"),
            transport=httpx.MockTransport(redirect),
        )
        assert not (await bridge.call(CONNECT, {}))["connected"]
        assert calls == ["test.invalid"] and bridge.store.token is None

    asyncio.run(scenario())


def test_disconnect_needs_server_confirmation():
    store = Memory()
    store.save("private")
    codes = iter([503, 401])

    def route(req):
        assert req.url.path == BASE + "device/disconnect"
        return httpx.Response(next(codes))

    async def scenario():
        bridge = Bridge(ORIGIN, transport=httpx.MockTransport(route), store=store)
        assert (await bridge.call(DISCONNECT, {}))["error"] == "unknown"
        assert store.token == "private"
        assert not (await bridge.call(DISCONNECT, {}))["connected"]
        assert store.token is None

    asyncio.run(scenario())
