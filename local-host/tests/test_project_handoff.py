"""Exercise OPS and desktop credentials separately against a synthetic inbox."""

import asyncio
import json
import time
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mailhub.projects import ProjectSpec

from local_host.app import create_host_app
from local_host.broker import build_broker
from local_host.config import HostSettings
from local_host.screening_routes import sign_token
from local_host.stores import LocalStores
from serve_project_bridge import REVIEWER, SCOPE, seed
from test_project_inbox import ROOT, URL, settings  # noqa: F401

ITEMS = "/v1/mail-host/projects/DEMO/task-items"
OPS = {
    "Authorization": "Bearer " + "x" * 40,
    "X-MailHub-Scope": SCOPE,
    "X-MailHub-Tenant": "b4-tenant",
    "X-MailHub-Subject": REVIEWER,
}


class SignRequests(httpx.Auth):
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw().hex()

    def sign(self, request, age=0):
        timestamp = str(int(time.time()) - age)
        data = [
            "mailhub-ops-v1",
            timestamp,
            request.method,
            request.url.path,
            *(
                request.headers["X-MailHub-" + name]
                for name in ("Tenant", "Scope", "Subject")
            ),
            json.loads(request.content) if request.content else None,
        ]
        message = json.dumps(
            data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        request.headers["X-MailHub-Timestamp"] = timestamp
        request.headers["X-MailHub-Signature"] = self.key.sign(message.encode()).hex()
        return request

    def auth_flow(self, request):
        if "X-MailHub-Subject" in request.headers:
            self.sign(request)
        yield request


def proof():
    return dict(
        task_id=str(uuid4()),
        version_id=str(uuid4()),
        acceptance_id=str(uuid4()),
        evidence_id=str(uuid4()),
        verdict="ACCEPTED",
    )


def host(config):
    return create_host_app(
        config,
        LocalStores(config.database_path, config.encryption_secret),
        build_broker(config, config.database_path),
    )


@pytest.fixture
async def bridge(settings):  # noqa: F811
    signer = SignRequests()
    app = host(replace(settings, ops_token="x" * 40, ops_verify_key=signer.public))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=URL,
            headers={"Origin": URL},
            auth=signer,
        ) as client,
    ):
        inbox = app.state.project_inbox
        yield client, inbox, seed(inbox)
        assert app.state.mail_outbox.list() == []


async def test_ops_opt_in_and_separate_credential(settings):  # noqa: F811
    app = host(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=URL
    ) as client:
        assert (await client.get(ITEMS, headers=OPS)).status_code == 404
    valid = replace(settings, ops_token="x" * 40, ops_verify_key=SignRequests().public)
    for invalid in (
        settings.service_token,
        settings.encryption_secret,
        "short",
        " " * 32,
        "replace-with-secrets.token_urlsafe(32)",
    ):
        with pytest.raises(ValueError, match="MAILHUB_OPS_TOKEN"):
            replace(valid, ops_token=invalid).validate_ops()
    for invalid in ("", "a" * 63, "G" * 64, "B" * 64, settings.encryption_secret):
        with pytest.raises(ValueError, match="MAILHUB_OPS_VERIFY_KEY"):
            replace(valid, ops_verify_key=invalid).validate_ops()
    with pytest.raises(ValueError, match="MAILHUB_HOST_SERVICE_TOKEN"):
        host(replace(settings, service_token="short", ops_token="invalid"))


@pytest.mark.parametrize(
    "mode",
    [
        "standalone",
        "legacy_token",
        "invalid_key",
        "invalid_token",
        "key_only",
        "offline",
    ],
)
async def test_standalone_workspace_without_ops_service(
    settings,  # noqa: F811
    mode,
    monkeypatch,
    caplog,
):
    signer = SignRequests()
    token = "x" * 40
    monkeypatch.setenv("MAILHUB_HOST_SERVICE_TOKEN", settings.service_token)
    monkeypatch.setenv("HOST_ENCRYPTION_SECRET", settings.encryption_secret)
    monkeypatch.setenv("HOST_DATABASE_PATH", str(settings.database_path))
    monkeypatch.delenv("MAILHUB_OPS_TOKEN", raising=False)
    monkeypatch.delenv("MAILHUB_OPS_VERIFY_KEY", raising=False)
    if mode not in {"standalone", "key_only"}:
        monkeypatch.setenv(
            "MAILHUB_OPS_TOKEN",
            settings.service_token if mode == "invalid_token" else token,
        )
    if mode not in {"standalone", "legacy_token"}:
        monkeypatch.setenv(
            "MAILHUB_OPS_VERIFY_KEY",
            "invalid-verify-key" if mode == "invalid_key" else signer.public,
        )
    config = HostSettings.from_env()
    app = host(config)
    disabled = mode not in {"standalone", "offline"}
    assert ("OPS handoff disabled" in caplog.text) == disabled
    for secret in (token, settings.service_token, signer.public, "invalid-verify-key"):
        assert secret not in caplog.text
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=URL,
            headers={"Origin": URL},
            auth=signer,
        ) as client,
    ):
        change = seed(app.state.project_inbox, approve=False)
        launch = sign_token(config.service_token, "launch", int(time.time()) + 60)
        assert (
            await client.post("/api/workspace/session", json={"token": launch})
        ).is_success
        assert (await client.get("/api/workspace/chat")).json()["messages"] == []
        dash = (await client.get(ROOT)).json()
        (pending,) = dash["report"]["pending"]
        assert pending["id"] == change
        raw = await client.get(ROOT + "/DEMO/sources/" + pending["source"] + "/raw")
        assert raw.status_code == 200 and b"client@example.test" in raw.content
        result = await client.post(
            ROOT + "/DEMO/review",
            json=dict(id=change, approve=True, expected_revision=None),
        )
        assert result.is_success
        report = (await client.get(ROOT)).json()["report"]
        assert report["items"][0]["revision"] == change and not report["pending"]
        response = await client.get(ITEMS, headers=OPS)
        assert response.status_code == (200 if mode == "offline" else 404)
        if mode != "offline":
            assert (
                await client.get(f"{ITEMS}/{change}", headers=OPS)
            ).status_code == 404
            assert (
                await client.post(
                    f"{ITEMS}/{change}/reply-draft", headers=OPS, json=proof()
                )
            ).status_code == 404
        assert app.state.mail_outbox.list() == []


@pytest.mark.parametrize("route", ["list", "item", "draft"])
async def test_signature_binds_request_and_expires(bridge, route):
    client, inbox, change = bridge
    url = ITEMS if route == "list" else f"{ITEMS}/{change}"
    if route == "draft":
        url += "/reply-draft"
    body = proof() if route == "draft" else None
    method = "POST" if body else "GET"

    def request():
        return client.build_request(method, url, headers=OPS, json=body)

    for invalid in (
        request(),
        SignRequests().sign(request()),
        client.auth.sign(request(), age=92),
        client.auth.sign(request(), age=-92),
    ):
        assert (await client.send(invalid, auth=None)).status_code == 401
    for field, value in [
        ("Subject", "reader"),
        ("Scope", "b" * 64),
        ("Tenant", "other"),
        ("Timestamp", "9" * 5000),
        ("Signature", "A" * 128),
    ]:
        invalid = client.auth.sign(request())
        invalid.headers["X-MailHub-" + field] = value
        assert (await client.send(invalid, auth=None)).status_code == 401
    signed = client.auth.sign(request())
    signed.url = signed.url.copy_with(path=url.replace("DEMO", "OTHER"))
    assert (await client.send(signed, auth=None)).status_code == 401
    if body:
        signed = client.auth.sign(request())
        changed = dict(body, acceptance_id=str(uuid4()))
        result = await client.post(url, headers=signed.headers, json=changed, auth=None)
        assert result.status_code == 401
    with inbox.data.connect() as db:
        assert not db.execute("SELECT 1 FROM project_reply_drafts").fetchone()


async def test_scoped_minimal_approved_plan_and_revocation(bridge):
    client, inbox, change = bridge
    url = ITEMS + "/" + change
    assert (await client.get(ITEMS)).status_code == 401
    assert (
        await client.get(ITEMS.split("/task-items")[0] + "/report", headers=OPS)
    ).status_code == 401
    assert (
        await client.get(ITEMS.replace("DEMO", "OTHER"), headers=OPS)
    ).status_code == 404
    for field, value, status in [
        ("X-MailHub-Scope", "b" * 64, 404),
        ("X-MailHub-Tenant", "other", 403),
        ("X-MailHub-Subject", "reader", 404),
        ("Authorization", "Bearer " + inbox.workspace.settings.service_token, 401),
    ]:
        headers = {**OPS, field: value}
        assert (await client.get(ITEMS, headers=headers)).status_code == status
        assert (await client.get(url, headers=headers)).status_code == status
        assert (
            await client.post(url + "/reply-draft", headers=headers, json=proof())
        ).status_code == status
    result = await client.get(ITEMS, headers=OPS)
    assert result.headers["cache-control"] == "no-store"
    (item,) = result.json()["data"]
    assert set(item) == {
        "scope",
        "project_code",
        "change_id",
        "topic_id",
        "title",
        "description",
    }
    assert item["change_id"] == change and item["scope"] == SCOPE
    assert item["title"] == "设备验收报告" and len(item["topic_id"]) == 64
    assert (await client.get(url, headers=OPS)).json() == {"data": item}
    inbox.configure(ProjectSpec(code="DEMO", name="项目", readers=[REVIEWER]))
    assert (
        await client.post(url + "/reply-draft", headers=OPS, json=proof())
    ).status_code == 404
    assert (await client.get(url, headers=OPS)).status_code == 404


async def test_revisions_and_ineligible_sources(bridge):
    client, inbox, change = bridge

    async def items():
        return (await client.get(ITEMS, headers=OPS)).json()["data"]

    (original,) = await items()
    prior = change
    for uid, (state, kind, approve) in enumerate(
        [
            ("processed", "plan", False),
            ("processed", "plan", True),
            ("processed", "done", True),
            ("partial", "plan", True),
            ("processed", "cancelled", True),
        ],
        start=2,
    ):
        inbox.store.save(
            SCOPE,
            "1",
            uid,
            state,
            dict(sender="", subject="", date=""),
            project="DEMO",
            raw=b"sample",
            changes=[dict(topic=original["title"], kind=kind, summary="调整计划")],
        )
        event = inbox.store.events(SCOPE, "DEMO")[-1]
        assert all(row["change_id"] != event["id"] for row in await items())
        inbox.review("DEMO", event["id"], approve, prior, REVIEWER)
        if not approve:
            assert await items() == [original]
            continue
        prior = event["id"]
        assert (await client.get(ITEMS + "/" + change, headers=OPS)).status_code == 404
        if kind == "plan" and state == "processed":
            (updated,) = await items()
            assert (
                updated["change_id"] == prior
                and updated["topic_id"] == original["topic_id"]
            )
        else:
            assert await items() == []


async def test_acceptance_draft_concurrent_replay_and_local_revision(bridge):
    client, inbox, change = bridge
    url = ITEMS + "/" + change + "/reply-draft"
    decision = proof()
    for invalid in [
        dict(decision, verdict="REJECTED"),
        dict(decision, to="attacker@example.test"),
        dict(decision, send=True),
        dict(decision, evidence_id=""),
        {k: v for k, v in decision.items() if k != "version_id"},
    ]:
        assert (await client.post(url, headers=OPS, json=invalid)).status_code == 422
    results = await asyncio.gather(
        *(client.post(url, headers=OPS, json=decision) for _ in range(4))
    )
    assert all(r.status_code == 200 and r.json() == results[0].json() for r in results)
    draft = results[0].json()["data"]
    assert (
        draft["status"] == "pending_review" and draft["task_id"] == decision["task_id"]
    )
    assert "验收" in draft["body"] and "to" not in draft
    for key in ("task_id", "acceptance_id", "version_id", "evidence_id"):
        assert (
            await client.post(url, headers=OPS, json={**decision, key: str(uuid4())})
        ).status_code == 409
    edit = ROOT + "/DEMO/reply-drafts/" + change
    body = dict(scope=SCOPE, revision=1, subject="确认范围", body="个人修订")
    assert (await client.post(edit, headers=OPS, json=body)).status_code == 401
    token = sign_token(
        inbox.workspace.settings.service_token, "launch", int(time.time()) + 60
    )
    assert (
        await client.post("/api/workspace/session", json={"token": token})
    ).is_success
    assert (await client.post(edit, json=dict(body, scope="b" * 64))).status_code == 404
    assert (await client.post(edit, json=body)).is_success
    assert (await client.post(edit, json=body)).status_code == 409
    dashboard = (await client.get(ROOT)).json()
    assert dashboard["account"]["scope"] == SCOPE
    (saved,) = dashboard["reply_drafts"]
    assert saved["revision"] == 2 and saved["body"] == body["body"]
    assert (await client.post(url, headers=OPS, json=decision)).json()["data"] == draft
    with inbox.data.connect() as db:
        (row,) = db.execute("SELECT payload FROM project_reply_drafts")
        assert "个人修订".encode() not in row[0]
        assert inbox.data.decode(row[0])["proof"] == decision


@pytest.mark.parametrize("legacy", [False, True])
async def test_replaced_item_cannot_replay_or_reuse_evidence(bridge, legacy):
    client, inbox, change = bridge
    decision = proof()
    old = f"{ITEMS}/{change}/reply-draft"
    first = await client.post(old, headers=OPS, json=decision)
    assert first.status_code == 200
    if legacy:
        with inbox.data.connect() as db:
            db.execute("DROP TABLE project_reply_evidence")
        inbox.store.initialize()
        assert (
            await client.post(old, headers=OPS, json=decision)
        ).json() == first.json()
    inbox.store.save(
        SCOPE,
        "1",
        2,
        "processed",
        dict(sender="", subject="", date=""),
        project="DEMO",
        raw=b"update",
        changes=[dict(topic="设备验收报告", kind="plan", summary="另交新版")],
    )
    revised = inbox.store.events(SCOPE, "DEMO")[-1]["id"]
    inbox.review("DEMO", revised, True, change, REVIEWER)
    assert (await client.post(old, headers=OPS, json=decision)).status_code == 404
    new = f"{ITEMS}/{revised}/reply-draft"
    reused = dict(proof(), evidence_id=decision["evidence_id"])
    assert (await client.post(new, headers=OPS, json=reused)).status_code == 409
    token = sign_token(
        inbox.workspace.settings.service_token, "launch", int(time.time()) + 60
    )
    assert (
        await client.post("/api/workspace/session", json={"token": token})
    ).is_success
    edit = ROOT + "/DEMO/reply-drafts/" + change
    result = await client.post(
        edit, json=dict(scope=SCOPE, revision=1, subject="原回复", body="修改")
    )
    assert result.status_code == 409
    assert (await client.post(new, headers=OPS, json=proof())).status_code == 200
