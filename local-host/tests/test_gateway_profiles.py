import httpx
import pytest

from local_host import gateway_profiles
from local_host.screening_store import ScreeningStore
from test_screening_security import _launch_token, screening_app, settings  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_gateway_profiles(screening_app, settings, monkeypatch, legacy):  # noqa: F811
    store = ScreeningStore(settings.database_path, settings.encryption_secret)
    old = dict(base_url="https://one.example/v1", model="old", api_key="secret-one")
    new = dict(base_url="https://two.example/v1", model="new", api_key="secret-two")
    if legacy:
        store.set_config("gateway", old)
    calls = []
    unavailable = False

    async def probe(candidate):
        calls.append((candidate.ai_gateway_url, candidate.ai_gateway_api_key))
        if unavailable:
            return dict(
                status="unavailable",
                model=candidate.ai_gateway_model,
                code="model_gateway_auth_failed",
            )
        return dict(
            status="ready", model=candidate.ai_gateway_model, code="model_gateway_ready"
        )

    monkeypatch.setattr(gateway_profiles, "gateway_health", probe)
    url = "http://127.0.0.1:8090"
    root = "/api/resume-screening"
    path = root + "/gateway/profiles"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url=url,
        headers={"Origin": url},
    ) as client:
        assert (await client.get(path)).status_code == 401
        assert (
            await client.post(
                root + "/session", json={"token": _launch_token(settings)}
            )
        ).is_success
        if not legacy:
            assert (await client.post(path, json=old)).is_success
        result = await client.post(path, json={**new, "name": "备用"})
        assert result.is_success, result.text
        assert "secret-" not in result.text and "api_key" not in result.text
        current, other = result.json()["profiles"]
        assert current["current"] and not other["current"]
        assert (await client.delete(path + "/" + current["id"])).status_code == 409
        route = path + "/" + other["id"]
        assert (await client.post(route + "/check")).is_success
        count = len(calls)
        edit = dict(id=other["id"], base_url=old["base_url"], model="replacement")
        assert (await client.post(path, json=edit)).status_code == 422
        assert len(calls) == count
        edit["base_url"] = new["base_url"]
        assert (await client.post(path, json=edit)).is_success
        assert calls[-1] == (new["base_url"], new["api_key"])
        unavailable = True
        assert (await client.post(route + "/activate")).status_code == 422
        assert store.config("gateway")["model"] == "old"
        unavailable = False
        assert (await client.post(route + "/activate")).is_success
        assert (await client.get(root + "/status")).json()["gateway"][
            "model"
        ] == "replacement"
        assert (
            await client.post(root + "/gateway", json={**new, "api_key": ""})
        ).is_success
        assert (await client.post(path + "/" + current["id"] + "/activate")).is_success
        assert calls[-1] == (old["base_url"], old["api_key"])
        with store.connect() as db:
            assert all(
                b"secret-" not in row[0]
                for row in db.execute("SELECT payload FROM screening_config")
            )
        assert (await client.delete(route)).is_success
        assert len((await client.get(path)).json()["profiles"]) == 1
