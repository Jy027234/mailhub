"""Hosted workspace tests with real SDK exchanges against synthetic HTTP responses."""

import asyncio
import json
from importlib.util import find_spec
from time import monotonic

import httpx
import pytest
from zhiziagent_core_sdk import PlatformPrincipal

from browser_auth import BrowserSessions, Session
from local_host.ai import GatewayError, _chat_completion, gateway_health
from model_delegation import OPERATION, validate_model
from runtimes import Workspaces
from server import build_app

ORIGIN = "https://host.example.test"
MODEL = {"mode": "agentctl", "base_url": "https://agent.example.test", "model": "chat"}
CONNECTIONS = {
    tid: {"connection_id": "connection-" + tid, "service_token": "service-" + tid}
    for tid in ("a", "b")
}


class Identity:
    base_url = "https://core.example.test"

    async def introspect_user(self, token):
        tid, uid = token.split(":")
        return PlatformPrincipal(
            uid, tid, "member", ("mail.read", "mail.connect"), ("mailhub",)
        )


@pytest.fixture
def workspaces(tmp_path):
    browser = BrowserSessions(Identity(), frozenset(CONNECTIONS), ORIGIN)
    for sid in ("a:1", "a:2", "b:1"):
        tenant, user = sid.split(":")
        browser.sessions[sid] = Session(sid, user, tenant, monotonic() + 60)
    return Workspaces(browser, tmp_path / "data", b"x" * 32, MODEL, CONNECTIONS)


def exchange(monkeypatch, replies):
    sent = {}

    async def core(request):
        body = json.loads(request.content)
        tid = body["subject_tenant_id"]
        assert (
            request.url
            == f"https://core.example.test/integration-connections/connection-{tid}/agentctl-token"
        )
        assert request.headers["Authorization"] == "Bearer service-" + tid
        assert set(body) == {
            "subject_tenant_id",
            "subject_user_id",
            "trace_id",
            "requested_scopes",
            "product_operation",
        }
        assert (
            body["requested_scopes"] == [OPERATION]
            and body["product_operation"] == OPERATION
        )
        key = "issued-" + str(len(sent))
        sent[key] = body
        reply = dict(
            access_token=key, tenant_id=tid, product_id="mailhub", expires_in=60
        )
        override = replies.pop(0) if replies else {}
        await asyncio.sleep(0)
        if isinstance(override, int):
            return httpx.Response(override, json={"detail": "denied"})
        return httpx.Response(200, json=reply | override)

    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kw: httpx.MockTransport(core)
    )
    return sent


async def complete(settings, agent, **changes):
    return await _chat_completion(
        base_url=settings.ai_gateway_url,
        api_key=settings.ai_gateway_api_key,
        delegate=settings.model_delegate,
        request_body={
            "model": "chat",
            "messages": [{"role": "user", "content": "test"}],
            **changes,
        },
        timeout=3,
        transport=httpx.MockTransport(agent),
    )


@pytest.mark.asyncio
async def test_simultaneous_users_and_tenants_keep_distinct_credentials(
    workspaces, monkeypatch
):
    issued = exchange(monkeypatch, [])
    seen = set()

    def agent(request):
        assert request.url == MODEL["base_url"] + "/model-gateway/complete"
        assert (
            "Authorization" not in request.headers
            and "X-Service-Token" not in request.headers
        )
        token = request.headers["X-Agentctl-Key"]
        assert token not in seen
        seen.add(token)
        grant = issued[token]
        body = json.loads(request.content)
        ctx = body["product_context"]
        assert all(body[k] == v for k, v in ctx.items())
        assert ctx["caller_user_id"] == grant["subject_user_id"]
        assert ctx["tenant_id"] == grant["subject_tenant_id"]
        assert ctx["trace_id"] == grant["trace_id"]
        assert ctx["product_id"] == ctx["source_product"] == "mailhub"
        assert ctx["adapter_id"] == "mailhub-backend" and ctx["permission_scope"] == [
            OPERATION
        ]
        assert ctx["product_operation"] == OPERATION
        return httpx.Response(
            200, json={"content": "ok", "usage": {"input": 4, "output": 1}}
        )

    owners = [("a", "1"), ("a", "2"), ("b", "1"), ("a", "1")]
    results = await asyncio.gather(
        *(complete(workspaces.settings(o), agent) for o in owners)
    )
    assert len(issued) == len(seen) == 4
    assert all(
        result["usage"] == {"prompt_tokens": 4, "completion_tokens": 1}
        for result in results
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        403,
        503,
        {"tenant_id": "b"},
        {"product_id": "other"},
        {"expires_in": 0},
        {"access_token": "service-a"},
        {"access_token": ""},
    ],
)
async def test_failed_exchange_cannot_reuse_token_or_static_credentials(
    workspaces, monkeypatch, reply
):
    issued = exchange(monkeypatch, [{}, reply])
    settings = workspaces.settings(("a", "1"))
    assert not settings.ai_gateway_api_key and "service-a" not in repr(
        settings.model_delegate
    )
    await complete(settings, lambda req: httpx.Response(200, json={"content": "ok"}))
    with pytest.raises(GatewayError):
        await complete(
            settings, lambda req: pytest.fail("dispatch after rejected exchange")
        )
    assert len(issued) == 2


@pytest.mark.asyncio
async def test_inactive_owner_and_injected_context_never_exchange(
    workspaces, monkeypatch
):
    issued = exchange(monkeypatch, [])
    settings = workspaces.settings(("a", "1"))
    with pytest.raises(GatewayError, match="invalid_request"):
        await complete(
            settings, None, caller_user_id="2", product_context={"tenant_id": "b"}
        )
    workspaces.browser.sessions.pop("a:1")
    assert (await gateway_health(settings))["code"] == "model_gateway_auth_failed"
    assert not issued


@pytest.mark.asyncio
async def test_tool_calls_are_converted_to_openai_function_calls(
    workspaces, monkeypatch
):
    exchange(monkeypatch, [])
    settings = workspaces.settings(("a", "1"))
    tool = {
        "type": "function",
        "function": {"name": "lookup", "parameters": {"type": "object"}},
    }

    def agent(request):
        body = json.loads(request.content)
        assert "stream" not in body
        assert body["tools"] == [tool] and body["tool_choice"] == "auto"
        return httpx.Response(
            200,
            json={
                "content": None,
                "finish_reason": "tool_calls",
                "usage": {"input": 15, "output": 6},
                "tool_calls": [
                    {"id": "request-1", "name": "lookup", "arguments": {"id": 2}}
                ],
            },
        )

    result = await complete(
        settings, agent, tools=[tool], tool_choice="auto", stream=False
    )
    with pytest.raises(GatewayError, match="invalid_request"):
        await complete(settings, agent, stream=True)
    choice = result["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    (call,) = choice["message"]["tool_calls"]
    assert call["type"] == "function" and call["id"] == "request-1"
    assert call["function"]["name"] == "lookup"
    assert json.loads(call["function"]["arguments"]) == {"id": 2}
    # The pinned b9 desktop SDK predates this optional driver. Where present,
    # exercise its own request builder and decoder against the same contract.
    if find_spec("agentctl") and find_spec("agentctl.embed.harness_gateway"):
        from agentctl.sdk.types import Message
        from local_host.native_gateway import NativeGateway

        native = NativeGateway(settings, transport=httpx.MockTransport(agent))
        decoded = await native(
            messages=[Message("user", "test")], tools=[tool], tool_choice="auto"
        )
        assert decoded.tool_calls[0].arguments == {"id": 2}
        assert (decoded.usage_input_tokens, decoded.usage_output_tokens) == (15, 6)
    with pytest.raises(GatewayError, match="invalid_response"):
        settings.model_delegate.response(
            {"content": "", "tool_calls": [{"id": "broken"}]}
        )


@pytest.mark.asyncio
async def test_stored_profiles_and_browser_updates_cannot_override_delegation(
    workspaces, tmp_path
):
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<html><head></head></html>")
    app = build_app(workspaces.browser, workspaces, web)
    headers = {
        "Origin": ORIGIN,
        "X-MailHub-Client": "workspace",
        "X-MailHub-Session": workspaces.browser.sessions["a:1"].key,
        "Cookie": "__Host-mailhub=a:1",
    }
    old = {"base_url": "https://old.invalid", "api_key": "stale", "model": "old"}
    try:
        async with workspaces.lease(("a", "1")) as local:
            service = local.state.resume_screening
            service.store.set_config("gateway", old)
            service.store.set_config("gateway_assignments", {"chat": "old"})
            assert service.model_settings("chat") is service.settings
        async with httpx.AsyncClient(
            base_url=ORIGIN, transport=httpx.ASGITransport(app=app), headers=headers
        ) as client:
            base = "/api/workspace/gateway"
            for path in ("", "/profiles", "/assignments", "/profiles/old/activate"):
                assert (await client.post(base + path, json=old)).status_code == 403
            result = await client.get(base + "/profiles")
            assert (
                result.status_code == 200
                and "old" not in result.text
                and "stale" not in result.text
            )
            assert result.json()["profiles"][0]["model"] == "chat"
    finally:
        await workspaces.close()


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "typo"},
        {"api_key": "static"},
        {"tenant_id": "one"},
        {"base_url": "http://untrusted.invalid"},
        {"base_url": "https://name:password@agent.invalid"},
    ],
)
def test_invalid_configuration_is_rejected(change):
    with pytest.raises(ValueError):
        validate_model(MODEL | change, CONNECTIONS)


@pytest.mark.parametrize(
    "connections",
    [
        {},
        {"tenant": {"connection_id": "missing-credential"}},
        {"a": CONNECTIONS["a"], "b": CONNECTIONS["a"]},
        {"a": CONNECTIONS["a"], "b": CONNECTIONS["b"] | {"service_token": "service-a"}},
        {"a": CONNECTIONS["a"] | {"service_token": "bad\nheader"}},
    ],
)
def test_invalid_or_shared_connections_are_rejected(connections):
    with pytest.raises(ValueError):
        validate_model(MODEL, connections)
