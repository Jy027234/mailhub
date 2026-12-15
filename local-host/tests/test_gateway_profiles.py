import httpx
import pytest

from local_host import gateway_profiles, resume_screening
from local_host.screening_store import ScreeningStore
from mailhub.resumes.screening import Criteria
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


@pytest.mark.asyncio
async def test_purpose_assignments(screening_app, settings, monkeypatch):  # noqa: F811
    service = screening_app.state.mail_outbox.service
    store = service.store
    current = dict(base_url="https://one.test/v1", model="one", api_key="secret-one")
    other = dict(
        id="other",
        name="",
        base_url="https://two.test/v1",
        model="two",
        api_key="secret-two",
    )
    store.set_config("gateway", current)
    store.set_config("gateway_alternatives", {"other": other})
    calls = []
    available = True
    busy = False

    async def probe(candidate):
        calls.append((candidate.ai_gateway_url, candidate.ai_gateway_api_key))
        if busy:
            monkeypatch.setattr(service, "active_id", lambda: "running")
        if not available:
            return dict(status="unavailable", code="model_gateway_auth_failed")
        return dict(status="ready", code="model_gateway_ready")

    monkeypatch.setattr(gateway_profiles, "gateway_health", probe)
    root = "/api/resume-screening"
    url = "http://127.0.0.1:8090"
    path = root + "/gateway/assignments"
    profiles = root + "/gateway/profiles"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url=url,
        headers={"Origin": url},
    ) as client:

        async def assign(**bindings):
            return await client.post(path, json={"assignments": bindings})

        assert (await assign(chat="other")).status_code == 401
        await client.post(root + "/session", json={"token": _launch_token(settings)})
        assert (await assign(unknown="other")).status_code == 422
        assert (await assign(chat="gone")).status_code == 404
        assert not calls
        assert service.model_settings("chat") == service.model_settings()

        available = False
        assert (await assign(chat="other")).status_code == 422
        available = True
        busy = True
        assert (await assign(chat="other")).status_code == 409
        assert (await assign(chat="other")).status_code == 409
        assert len(calls) == 2
        assert not store.config("gateway_assignments")
        busy = False
        monkeypatch.setattr(service, "active_id", lambda: None)
        calls.clear()

        bindings = dict(
            chat="other", analysis="other", writing="original", screening="other"
        )
        result = await assign(**bindings)
        assert result.is_success and "secret-" not in result.text
        assert result.json()["assignments"] == bindings
        assert calls == [
            (current["base_url"], current["api_key"]),
            (other["base_url"], other["api_key"]),
        ]
        assert service.model_settings("screening").ai_gateway_model == "two"
        assert service.model_settings("projects").ai_gateway_model == "one"
        assert (await client.delete(profiles + "/other")).status_code == 409
        edit = dict(id="other", base_url=current["base_url"], model="two")
        assert (await client.post(profiles, json=edit)).status_code == 422
        assert len(calls) == 2

        assert (await client.post(profiles + "/other/activate")).is_success
        assert service.model_settings("projects").ai_gateway_model == "two"
        assert service.model_settings("chat").ai_gateway_api_key == "secret-two"
        assert service.model_settings("writing").ai_gateway_api_key == "secret-one"
        assert (await client.delete(profiles + "/original")).status_code == 409
        assert (await assign()).json()["assignments"] == {}
        assert calls[-1] == (other["base_url"], other["api_key"])
        assert service.model_settings("writing") == service.model_settings()
        assert (await client.delete(profiles + "/original")).is_success


@pytest.mark.asyncio
async def test_screening_probes_assigned_profile_only(screening_app, monkeypatch):  # noqa: F811
    service = screening_app.state.mail_outbox.service
    service.store.set_config(
        "account",
        {
            "email_address": "example@test.org",
            "imap_host": "example.test",
            "imap_port": 993,
            "folders": [{"name": "INBOX", "folder_ref": "INBOX"}],
        },
    )
    service.store.set_config(
        "gateway", dict(base_url="https://one.test", model="one", api_key="one")
    )
    service.store.set_config(
        "gateway_alternatives",
        {
            "other": dict(
                id="other", base_url="https://two.test", model="two", api_key="two"
            )
        },
    )
    service.store.set_config("gateway_assignments", {"screening": "other"})

    async def health(candidate):
        assert candidate.ai_gateway_url == "https://two.test"
        assert candidate.ai_gateway_api_key == "two"
        return {"status": "ready", "model": "two"}

    monkeypatch.setattr(resume_screening, "gateway_health", health)
    monkeypatch.setattr(service, "_launch", lambda job_id: None)
    job = await service.start(Criteria(folders=["INBOX"]))
    assert job["model"] == "two"
    assert service.gateway["status"] == "unknown"
    service.store.set_config("gateway_alternatives", {})
    with pytest.raises(
        resume_screening.ScreeningError, match="model_gateway_profile_missing"
    ):
        service.model_settings("screening")
