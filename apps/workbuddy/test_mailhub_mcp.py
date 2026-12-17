"""No live workspaces or GUI required."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from mailhub_mcp import Bridge, CONNECT, DISCONNECT, PROJECTS, SEARCH, TASKS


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
                }
                assert not (await session.list_resources()).resources
                response = await session.call_tool(PROJECTS, {})
                assert response.structured_content["connected"] is False
                denied = await session.call_tool(PROJECTS, {"tenant_id": "other"})
                assert denied.is_error

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))


def test_scoped_projection_and_revocation():
    requests = []

    def route(req):
        requests.append(req.url.path)
        assert req.headers["Origin"] == "https://test.invalid"
        if req.url.path == "/v1/auth/login":
            return httpx.Response(
                200,
                json=dict(enabled=True, session_key="private"),
                headers={
                    "Set-Cookie": "__Host-mailhub=secret; Secure; HttpOnly; Path=/"
                },
            )
        assert req.headers["X-MailHub-Session"] == "private"
        assert req.headers["cookie"] == "__Host-mailhub=secret"
        if req.url.path == "/v1/account":
            return httpx.Response(200, json=dict(enabled=True, session_key="private"))
        if req.url.path == "/v1/auth/logout":
            return httpx.Response(204)
        if req.url.path == "/api/workspace/mailbox/list":
            assert json.loads(req.content) == {"query": "申请", "refresh": False}
            return httpx.Response(
                200,
                json=dict(
                    total=3,
                    matched=2,
                    items=[
                        dict(
                            subject="申请进展",
                            date="2026-12-17",
                            address="secret",
                            body_text="private",
                        ),
                        dict(subject="其他申请", date="2026-12-16"),
                    ],
                ),
            )
        assert req.url.path == "/api/workspace/projects"
        if requests.count(req.url.path) > 2:
            return httpx.Response(403)
        groups = [
            dict(
                name="申请",
                status="复核",
                summary="待核实",
                sources=[{"quote": "secret"}],
                tasks=[
                    dict(text="已结束", done=True),
                    dict(text="无期限", done=False),
                    dict(
                        text="核对",
                        due="2026-12-20",
                        estimated=True,
                        done=False,
                        quote="secret",
                    ),
                ],
            ),
            dict(name="报价", summary="private", tasks=[]),
        ]
        return httpx.Response(200, json={"discovery": {"groups": groups}})

    async def scenario():
        bridge = Bridge(
            "https://test.invalid/",
            prompt=lambda _: dict(identifier="id", password="secret"),
            transport=httpx.MockTransport(route),
        )
        assert not (await bridge.call(PROJECTS, {}))["connected"]
        for name, args in [
            (CONNECT, dict(password="x")),
            (SEARCH, dict(tenant_id="other")),
            (TASKS, dict(limit=True)),
            (PROJECTS, dict(limit=11)),
            (SEARCH, dict(query="a" * 121)),
            ("send", {}),
        ]:
            with pytest.raises(ValueError):
                await bridge.call(name, args)
        assert not requests
        assert (await bridge.call(CONNECT, {}))["connected"]
        assert (await bridge.call(CONNECT, {}))["connected"]
        assert requests == ["/v1/auth/login", "/v1/account"]
        mail = await bridge.call(SEARCH, dict(query="申请", limit=1))
        assert mail["items"] == [dict(subject="申请进展", date="2026-12-17")]
        projects = await bridge.call(PROJECTS, dict(query="申请"))
        assert projects["matched"] == 1 and projects["items"][0]["open_tasks"] == 2
        tasks = await bridge.call(TASKS, dict(query="申请"))
        assert [t["task"] for t in tasks["items"]] == ["核对", "无期限"]
        assert tasks["items"][0]["estimated"]
        for value in [mail, projects, tasks]:
            assert "private" not in str(value) and "secret" not in str(value)
        assert not (await bridge.call(TASKS, {}))["connected"]
        assert bridge.session is None and requests[-1] == "/v1/auth/logout"
        assert not (await bridge.call(DISCONNECT, {}))["connected"]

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
        bridge = Bridge("https://test.invalid", prompt=lambda _: {})
        cancelled = await bridge.call(CONNECT, {})
        assert not cancelled["connected"] and "超时" in cancelled["message"]
        assert bridge.session is None
        calls = []

        def redirect(req):
            calls.append(req.url.host)
            return httpx.Response(307, headers={"Location": "https://other.invalid"})

        bridge = Bridge(
            "https://test.invalid",
            prompt=lambda _: dict(identifier="test", password="secret"),
            transport=httpx.MockTransport(redirect),
        )
        assert not (await bridge.call(CONNECT, {}))["connected"]
        assert calls == ["test.invalid"] and bridge.session is None

    asyncio.run(scenario())
