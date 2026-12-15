"""In-process tests for the screening workspace's local session boundary."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from local_host.config import HostSettings
from local_host.resume_screening import ScreeningService
from local_host.mail_outbox import MailOutbox
from local_host.screening_routes import COOKIE, build_screening_routes, sign_token
from local_host.stores import LocalStores


@pytest.fixture()
def settings(tmp_path: Path) -> HostSettings:
    return HostSettings(
        service_token="screening-test-service-token-0123456789",
        encryption_secret="screening-test-encryption-secret-0123456789",
        database_path=tmp_path / "screening.db",
        mailhub_api_url="http://127.0.0.1:8000",
        gmail_enabled=False,
        gmail_client_id="",
        gmail_client_secret="",
        gmail_redirect_uri="http://127.0.0.1:8090/oauth/gmail/callback",
        gmail_scopes=(),
        ai_gateway_url=None,
        ai_gateway_model="",
        ai_gateway_api_key="",
    )


@pytest.fixture()
def screening_app(settings: HostSettings) -> FastAPI:
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    service = ScreeningService(settings, stores)
    service.initialize()
    outbox = MailOutbox(service)
    outbox.initialize()
    app = FastAPI()
    app.include_router(build_screening_routes(service, outbox))
    app.state.mail_outbox = outbox
    return app


def _launch_token(settings: HostSettings) -> str:
    return sign_token(settings.service_token, "launch", int(time.time()) + 60)


@pytest.mark.asyncio
async def test_custom_mailbox_checks_do_not_send_or_replace_existing_login(
    screening_app: FastAPI, settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import smtplib
    from types import SimpleNamespace

    service = screening_app.state.mail_outbox.service
    service.credentials.initialize()
    previous = dict(
        email_address="user@example.test",
        imap_host="old.example.test",
        imap_port=993,
        credential_ref="old-credential",
        folders=[],
    )
    service.store.set_config("account", previous)
    body = dict(
        email_address=previous["email_address"],
        authorization_code="temporary-code",
        imap_host="imap.other.test",
        imap_port=1993,
        smtp_host="smtp.other.test",
        smtp_port=1465,
    )
    log = []

    class Inbox:
        def __init__(self, account):
            assert (
                account["imap_host"] == body["imap_host"]
                and account["imap_port"] == 1993
            )

        def _connect(self, auth):
            assert auth == {
                "username": body["email_address"],
                "password": body["authorization_code"],
            }
            return self

        def list_folders(self, auth):
            self._connect(auth)
            return [SimpleNamespace(name="INBOX", folder_ref="INBOX", selectable=True)]

        def status(self, folder, fields):
            return "OK", [b"INBOX (MESSAGES 12)"]

        def select(self, folder, readonly):
            assert readonly is True and folder == "INBOX"
            return "OK", [b"8"]

        def response(self, key):
            return "OK", [b"1"]

        def uid(self, *args):
            assert args == ("SEARCH", "", "ALL")
            return "OK", [b"1 3 5"]

        def logout(self):
            log.append("logout")

    class Submit:
        def __init__(self, host, port, *, timeout, context=None):
            assert host == body["smtp_host"] and port in (1465, 587)
            self.secure = bool(context and context.check_hostname)
            assert self.secure == (port == 1465)

        def ehlo(self):
            log.append("ehlo")

        def has_extn(self, key):
            return key == "starttls"

        def starttls(self, *, context):
            assert context.check_hostname
            self.secure = True
            log.append("starttls")

        def login(self, user, password):
            assert self.secure and user == body["email_address"]
            assert password == body["authorization_code"]
            log.append("login")
            if password == "denied":
                raise smtplib.SMTPAuthenticationError(535, b"secret reply")

        def quit(self):
            log.append("quit")

    monkeypatch.setattr(service, "reader", Inbox)
    monkeypatch.setattr(smtplib, "SMTP_SSL", Submit)
    monkeypatch.setattr(smtplib, "SMTP", Submit)
    root = "/api/resume-screening/connect"
    check = root + "/check"
    origin = "http://127.0.0.1:8090"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url=origin,
        headers={"Origin": origin},
    ) as client:
        assert (await client.post(check, json=body)).status_code == 401
        await client.post(
            "/api/resume-screening/session", json={"token": _launch_token(settings)}
        )
        assert (
            await client.post(
                check, json=body, headers={"Origin": "https://other.test"}
            )
        ).status_code == 403
        for invalid in (
            {"imap_host": "https://imap.example.org"},
            {"smtp_port": True},
            {"imap_port": 65536},
            {"smtp_host": "bad..host"},
            {"email_address": "user@gmail.com"},
        ):
            assert (
                await client.post(check, json={**body, **invalid})
            ).status_code == 422
        assert not log
        result = await client.post(check, json=body)
        assert result.json() == {
            "imap": {"ok": True, "visible": 3, "reported": 12},
            "smtp": {"ok": True},
        }
        assert sorted(log) == ["ehlo", "login", "logout", "quit"]
        assert service.store.config("account") == previous
        body.update(authorization_code="denied", smtp_port=587)
        result = await client.post(check, json=body)
        assert result.json()["smtp"] == {
            "ok": False,
            "code": "smtp_authentication_failed",
        }
        assert "starttls" in log and "secret reply" not in result.text
        assert (await client.post(root, json=body)).status_code == 503
        assert service.store.config("account") == previous
        body.update(authorization_code="fresh", smtp_port=1465)
        saved = await client.post(root, json=body)
        assert saved.is_success and saved.json()["smtp_port"] == 1465
        assert "credential_ref" not in saved.text and "fresh" not in saved.text
        account = service.store.config("account")
        assert account["custom_servers"] and account["smtp_host"] == body["smtp_host"]
        assert service.credential(account)["password"] == "fresh"
        assert not screening_app.state.mail_outbox.list()


@pytest.mark.asyncio
async def test_thread_management_preserves_chat_context_and_isolates_accounts(
    screening_app: FastAPI,
    settings: HostSettings,
) -> None:
    from local_host.screening_store import ScreeningStore

    store = ScreeningStore(settings.database_path, settings.encryption_secret)
    account = {"email_address": "local@example.org", "credential_ref": "mail1"}
    store.set_config("account", account)
    legacy = {
        "id": "original",
        "role": "user",
        "content": "需要整理验收凭证",
        "created_at": "2026-12-14T08:00:00Z",
        "job_id": "older-screening",
    }
    store.set_config(
        "resume_screening_chat",
        {
            "messages": [legacy],
            "last_criteria": {"position": "会计"},
        },
    )
    url = "http://127.0.0.1:8090"
    root = "/api/resume-screening"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url=url,
        headers={"Origin": url},
    ) as client:
        assert (await client.post(root + "/chat/history", json={})).status_code == 401
        assert (
            await client.post(
                root + "/session", json={"token": _launch_token(settings)}
            )
        ).is_success

        async def current():
            return (await client.get(root + "/chat")).json()

        async def change(action, **kw):
            sid = (await current())["conversation"]["id"]
            response = await client.post(
                root + "/chat/manage", json={"action": action, "current": sid, **kw}
            )
            assert response.is_success, response.text
            return response.json()

        async def search(query=""):
            return (
                await client.post(root + "/chat/history", json={"query": query})
            ).json()["items"]

        original = await current()
        first = original["conversation"]["id"]
        assert original["messages"] == [legacy]
        assert (await search())[0]["view"] == "screening"
        cleared = await change("clear")
        assert cleared["messages"] == [] and cleared["conversation"]["hidden"] == 1
        assert (await current())["messages"] == []
        assert (await change("reveal"))["messages"] == [legacy]
        await change("rename", target=first, title="供应商")
        await change("pin", target=first, enabled=True)
        new = await change("new", view="outbox")
        assert (
            not new["messages"]
            and new["conversation"]["isolated"]
            and not new["outbox_id"]
        )
        assert (await search("凭证"))[0]["title"] == "供应商"
        assert (await search("供应商"))[0]["pinned"]
        stale = await client.post(
            root + "/chat", json={"message": "继续", "conversation_id": first}
        )
        assert stale.status_code == 409
        assert (await current())["messages"] == []
        assert (await change("view", view="screening"))["messages"] == [legacy]
        await change("archive", target=first, enabled=True)
        assert (await search("凭证"))[0]["archived"]
        await change("archive", target=first, enabled=False)
        assert (await change("open", target=first))["messages"] == [legacy]
        store.set_config("account", {**account, "credential_ref": "other"})
        assert not (await search("凭证"))
        other = (await current())["conversation"]["id"]
        assert (
            await client.post(
                root + "/chat/manage",
                json={"current": other, "target": first, "action": "open"},
            )
        ).status_code == 404
        store.set_config("account", account)
        assert (await current())["conversation"]["id"] == first
        await change("delete", target=first)
        assert not (await search("凭证"))
        assert store.config("account") == account


def test_gateway_environment_url_cannot_embed_credentials(
    settings: HostSettings,
) -> None:
    invalid = replace(
        settings,
        ai_gateway_url="https://user:secret@example.test/v1",
        ai_gateway_model="model",
        ai_gateway_api_key="test-key",
    )
    with pytest.raises(ValueError, match="must not carry credentials"):
        invalid.validate()


@pytest.mark.asyncio
async def test_launch_token_is_one_time_and_sets_http_only_scoped_cookie(
    screening_app: FastAPI, settings: HostSettings
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url="http://127.0.0.1:8090",
    ) as client:
        response = await client.post(
            "/api/resume-screening/session",
            headers={"Origin": "http://127.0.0.1:8090"},
            json={"token": _launch_token(settings)},
        )
        assert response.status_code == 200
        assert response.json() == {"authenticated": True}
        cookie = response.headers["set-cookie"].casefold()
        assert f"{COOKIE}=" in cookie
        assert "httponly" in cookie
        assert "samesite=strict" in cookie
        assert "path=/api/resume-screening" in cookie
        assert "max-age=604800" in cookie
        authenticated = await client.get("/api/resume-screening/status")
        assert authenticated.status_code == 200


@pytest.mark.asyncio
async def test_replaying_the_same_launch_token_is_rejected(
    screening_app: FastAPI, settings: HostSettings
) -> None:
    token = _launch_token(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url="http://127.0.0.1:8090",
    ) as client:
        headers = {"Origin": "http://127.0.0.1:8090"}
        first = await client.post(
            "/api/resume-screening/session", headers=headers, json={"token": token}
        )
        second = await client.post(
            "/api/resume-screening/session", headers=headers, json={"token": token}
        )

    assert first.status_code == 200
    assert second.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "client_address", "origin"),
    [
        ("http://attacker.example", ("127.0.0.1", 4567), "http://attacker.example"),
        ("http://127.0.0.1:8090", ("203.0.113.7", 4567), "http://127.0.0.1:8090"),
        ("http://127.0.0.1:8090", ("127.0.0.1", 4567), "http://attacker.example"),
    ],
)
async def test_login_rejects_non_loopback_or_cross_origin_requests(
    screening_app: FastAPI,
    settings: HostSettings,
    base_url: str,
    client_address: tuple[str, int],
    origin: str,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app, client=client_address),
        base_url=base_url,
    ) as client:
        response = await client.post(
            "/api/resume-screening/session",
            headers={"Origin": origin},
            json={"token": _launch_token(settings)},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_workspace_api_requires_the_http_only_session_cookie(
    screening_app: FastAPI, settings: HostSettings
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url="http://127.0.0.1:8090",
    ) as client:
        anonymous = await client.get("/api/resume-screening/status")
        assert anonymous.status_code == 401
        for path in (
            "/chat",
            "/outbox",
            "/outbox/missing",
            "/outbox/missing/messages/missing/raw",
            "/jobs/missing/messages/missing",
            "/jobs/missing/messages/missing/raw",
        ):
            assert (await client.get("/api/resume-screening" + path)).status_code == 401
        assert (
            await client.post(
                "/api/resume-screening/chat",
                headers={"Origin": "http://127.0.0.1:8090"},
                json={"message": "筛选会计简历"},
            )
        ).status_code == 401
        assert (
            await client.post(
                "/api/resume-screening/outbox/missing/send",
                headers={"Origin": "http://127.0.0.1:8090"},
                json={"revision": 1},
            )
        ).status_code == 401
        assert (
            await client.patch(
                "/api/resume-screening/outbox/missing",
                headers={"Origin": "http://127.0.0.1:8090"},
                json={"revision": 1, "to": [], "subject": "草稿", "body_text": "正文"},
            )
        ).status_code == 401

        login = await client.post(
            "/api/resume-screening/session",
            headers={"Origin": "http://127.0.0.1:8090"},
            json={"token": _launch_token(settings)},
        )
        assert login.status_code == 200
        authenticated = await client.get("/api/resume-screening/status")

    assert authenticated.status_code == 200
    assert authenticated.json()["account"]["connected"] is False


@pytest.mark.asyncio
async def test_outbox_writes_require_same_origin_and_reject_unknown_fields(
    screening_app: FastAPI, settings: HostSettings
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=screening_app),
        base_url="http://127.0.0.1:8090",
    ) as client:
        headers = {"Origin": "http://127.0.0.1:8090"}
        await client.post(
            "/api/resume-screening/session",
            headers=headers,
            json={"token": _launch_token(settings)},
        )
        for method, path, body in (
            ("POST", "/outbox/missing/send", {"revision": 1}),
            (
                "PATCH",
                "/outbox/missing",
                {"revision": 1, "to": [], "subject": "草稿", "body_text": "正文"},
            ),
        ):
            wrong_origin = await client.request(
                method,
                "/api/resume-screening" + path,
                json=body,
                headers={"Origin": "https://attacker.example"},
            )
            assert wrong_origin.status_code == 403
            invalid = await client.request(
                method,
                "/api/resume-screening" + path,
                json={**body, "smtp_host": "attacker.example"},
                headers=headers,
            )
            assert invalid.status_code == 422
        invalid_context = await client.post(
            "/api/resume-screening/chat",
            headers=headers,
            json={
                "message": "发送这封邮件",
                "context": {"smtp_host": "attacker.example"},
            },
        )
        assert invalid_context.status_code == 422
        state = (await client.get("/api/resume-screening/chat")).json()
        assert state["messages"] == []
        assert state["outbox_id"] is None
        assert (await client.get("/api/resume-screening/outbox")).json() == {
            "items": []
        }
