from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from mailhub_online import _core_url, _pilot_tenants, build_app
from zhiziagent_core_sdk import AsyncCoreClient


@pytest.mark.parametrize(
    "origin",
    [
        "http://core.test",
        "https://user@core.test",
        "https://core.test/?auth",
        "https://core.test#fragment",
        "https://core.test/auth",
        "https://core.test:0",
    ],
)
def test_invalid_core_url(origin):
    with pytest.raises(ValueError):
        _core_url(origin)


@pytest.mark.parametrize("value", ["", "*", "t1,", "t1, t2 *"])
def test_no_implicit_pilot_access(value):
    with pytest.raises(ValueError):
        _pilot_tenants(value)


@pytest.fixture
def client():
    payload = {
        "active": True,
        "actor_type": "user",
        "tenant_id": "tenant1",
        "user_id": "user1",
        "role": "member",
        "permissions": ["mail.read"],
        "apps": ["mailhub"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/readyz":
            return httpx.Response(503)
        assert request.url.path == "/auth/introspect" and request.method == "POST"
        token = request.headers["authorization"].split(" ")[1]
        if token == "unavailable":
            raise httpx.ConnectError("private upstream detail")
        if token == "bad-response":
            return httpx.Response(200, json={"active": True, "actor_type": "user"})
        if token.isdigit():
            return httpx.Response(int(token), text="private upstream detail")
        return httpx.Response(200, json=payload)

    repo = AsyncMock(spec=SqlAlchemyMailRepository)
    core = AsyncCoreClient(base_url="https://core.test", transport=httpx.MockTransport(handler))
    with TestClient(
        build_app(core, repo, _pilot_tenants("tenant1, tenant2"), public_origin="https://host.test")
    ) as web:
        yield web, payload
    repo.list_connections.assert_not_awaited()
    repo.dispose.assert_awaited_once()


def test_each_request_rechecks_access(client):
    web, payload = client
    headers = {"Authorization": "Bearer valid"}
    response = web.get("/v1/session?tenant_id=fake", headers=headers)
    assert response.json() == {"user_id": "user1", "tenant_id": "tenant1", "role": "member"}
    assert response.headers["cache-control"] == "no-store"
    payload["permissions"] = []
    assert web.get("/v1/mail/connections", headers=headers).status_code == 403
    payload["tenant_id"] = "other"
    assert web.get("/v1/session", headers=headers).status_code == 403
    payload.update(tenant_id="tenant1", apps=["mail"])
    assert web.get("/v1/session", headers=headers).status_code == 403
    payload.update(apps=["mailhub"], actor_type="service_account")
    assert web.get("/v1/session", headers=headers).status_code == 401
    payload.update(actor_type="user", active=False)
    assert web.get("/v1/session", headers=headers).status_code == 401


@pytest.mark.parametrize(
    "token, expected",
    [
        ("401", 401),
        ("403", 403),
        ("500", 503),
        ("bad-response", 503),
        ("unavailable", 503),
    ],
)
def test_platform_errors(client, token, expected):
    web, _ = client
    result = web.get("/v1/mail/connections", headers={"Authorization": f"Bearer {token}"})
    assert result.status_code == expected
    assert "private" not in result.text
    assert result.headers["cache-control"] == "no-store"


def test_no_local_fallback_or_ambiguous_identity(client):
    web, _ = client
    path = "/v1/mail/connections"
    auth = ("Authorization", "Bearer valid")
    assert web.get("/healthz").status_code == 200
    assert web.get("/readyz").status_code == 503
    assert web.get("/workspace/").status_code == 200
    assert web.get("/workspace/api/settings").status_code == 404
    assert web.post(path, headers=[auth]).status_code == 405
    assert web.get(path).status_code == 401
    assert web.get(path, headers=[auth, auth]).status_code == 401
    for key in ("X-MailHub-Subject", "X-MailHub-Tenant"):
        assert web.get(path, headers=[auth, (key, "forged")]).status_code == 400


def test_browser_auth_origin_and_redaction(client):
    web, _ = client
    path = "/v1/auth/login"
    data = {"identifier": "a@example.com", "password": "never-echo"}
    headers = {"Origin": "https://host.test", "X-MailHub-Client": "workspace"}
    assert web.post(path, json=data).status_code == 403
    assert (
        web.post(path, json=data, headers={**headers, "Origin": "https://other.test"}).status_code
        == 403
    )
    invalid = web.post(path, json={**data, "tenant_id": "forged"}, headers=headers)
    assert invalid.status_code == 422 and "never-echo" not in invalid.text
    result = web.post(
        "/v1/auth/invite",
        headers=headers,
        json={"invitation": "https://example.org/?invite=invalid", "password": "never-echo"},
    )
    assert result.status_code == 422 and "never-echo" not in result.text
