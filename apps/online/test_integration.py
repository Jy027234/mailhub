"""Opt-in integration check against Core source and a disposable PostgreSQL database."""

import asyncio
import json
import os
import secrets
from contextlib import AsyncExitStack
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from mail_sync import MailSync
from mailhub.connectors.imap_inventory import HeaderDelta, MessageHeader
from mailhub.domain import (
    ConnectionStatus,
    MailboxConnection,
    MailMessageProjection,
    MailThread,
    ProviderName,
    utc_now,
)
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from mailhub_online import build_app
from ocr import OcrConfig
from online_assistant import OnlineAssistant
from pilot_check import check_app
from shared_projects import SharedProjects
from sqlalchemy.engine import make_url
from workspace_jobs import WorkspaceJobs
from zhiziagent_core_sdk import (
    AgentctlProductConnection,
    AsyncAgentctlIdentity,
    AsyncCoreClient,
    PlatformPrincipal,
)


def _database(key: str) -> SqlAlchemyMailRepository:
    url = os.environ[key]
    parsed = make_url(url)
    if parsed.database != "mailhub_online_check" or parsed.host != "127.0.0.1" or parsed.query:
        raise ValueError("use an isolated local mailhub_online_check test database")
    return SqlAlchemyMailRepository.from_url(url, pool_size=1, max_overflow=0)


@pytest.mark.skipif(
    not os.getenv("MAILHUB_CHECK_SYNC_URL"), reason="requires disposable PostgreSQL"
)
@pytest.mark.asyncio
async def test_organization_snapshot_visibility_and_revocation():
    from fastapi import HTTPException
    from sqlalchemy import text

    repo = _database("MAILHUB_CHECK_SYNC_URL")
    service = SharedProjects(repo, secrets.token_bytes(32))
    tenant = uuid4().hex
    owner, member, outside = [
        PlatformPrincipal(uuid4().hex, tid, "member", ("mail.read",), ("mailhub",))
        for tid in (tenant, tenant, uuid4().hex)
    ]
    project = {
        "id": uuid4().hex,
        "name": "验收",
        "summary": "准备资料",
        "todos": ["核实时间"],
        "sources": [{"subject": "仅本人可见"}],
    }
    check = AsyncMock()
    try:
        await service.check_ready()
        await service.publish(owner, project, check)
        (item,) = await service.list(member)
        assert not item["mine"] and set(item) == {
            "id",
            "name",
            "summary",
            "todos",
            "expires_at",
            "mine",
        }
        assert await service.list(outside) == []
        from uuid import UUID

        sid = UUID(item["id"])
        with pytest.raises(HTTPException, match="mailhub_share_missing"):
            await service.revoke(member, sid, check)
        async with repo._begin(tenant_id=tenant, subject_id=member.user_id) as conn:
            assert not await conn.scalar(
                text("DELETE FROM mail_shared_projects WHERE share_id=:id RETURNING 1"), {"id": sid}
            )
        await service.publish(owner, project | {"summary": "已核对"}, check)
        (updated,) = await service.list(member)
        assert updated["id"] == item["id"] and updated["summary"] == "已核对"
        await service.revoke(owner, sid, check)
        assert not await service.list(member)
    finally:
        await repo.dispose()


@pytest.mark.skipif(not os.getenv("MAILHUB_CHECK_URL"), reason="requires disposable PostgreSQL")
@pytest.mark.asyncio
async def test_core_and_postgres() -> None:
    from zhiziagent_platform_core import app as core_app
    from zhiziagent_platform_core.models import (
        AppModule,
        TenantApp,
        TenantMember,
        UserAppGrant,
    )
    from zhiziagent_platform_core.settings import Settings

    example = Path(core_app.__file__).resolve().parents[2] / "examples/invited_product/mailhub.json"
    manifest = json.loads(example.read_text(encoding="utf-8"))["manifest"]
    platform = core_app.create_app(
        Settings(
            _env_file=None,
            app_env="test",
            database_url=f"sqlite:///file:{uuid4().hex}?mode=memory&cache=shared&uri=true",
            jwt_secret=secrets.token_hex(32),
            auto_create_schema=True,
        )
    )
    transport = httpx.ASGITransport(app=platform)
    core = AsyncCoreClient(base_url="https://core.test", transport=transport)
    writer = _database("MAILHUB_CHECK_OWNER_URL")
    reader = _database("MAILHUB_CHECK_URL")

    async with (
        platform.router.lifespan_context(platform),
        AsyncExitStack() as stack,
        httpx.AsyncClient(transport=transport, base_url="https://core.test") as auth,
    ):
        password = secrets.token_urlsafe(20)

        async def register(name):
            result = await auth.post(
                "/auth/register",
                json={
                    "email": f"{name}@example.com",
                    "password": password,
                    "display_name": name,
                    "tenant_name": f"Check {name}",
                },
            )
            assert result.status_code == 201
            return result.json()

        def headers(identity):
            return {"Authorization": "Bearer " + identity["access_token"]}

        alice, bob = await register("alice"), await register("bob")
        tenants = frozenset([alice["tenant_id"], bob["tenant_id"]])
        gateway = MagicMock()
        gateway.enabled.side_effect = lambda user: user.tenant_id == alice["tenant_id"]
        gateway.aclose = AsyncMock()
        gateway.identities.return_value = {}
        gateway.summarize = AsyncMock(return_value="测试简报 · 仅依据主题")
        gateway.compose = AsyncMock(return_value="主题：验收安排\n请核对验收日期。")

        async def organize(user, items, text):
            assert text == "整理验收邮件"
            return [
                {"name": "验收", "summary": "验收安排待核对", "message_ids": [next(iter(items))]}
            ]

        gateway.organize = AsyncMock(side_effect=organize)
        gateway.review = AsyncMock(
            return_value={"progress": "已提到验收安排", "risks": "日期尚待核对"}
        )
        jobs = None
        if os.getenv("MAILHUB_CHECK_SYNC_URL"):
            sync_repo = _database("MAILHUB_CHECK_SYNC_URL")
            key = secrets.token_bytes(32)
            sync = MailSync(sync_repo, key, reader_factory=_TestMailbox)
            gateway.consult = AsyncMock(return_value="已收到验收安排，将核对资料。")
            gateway.answer = AsyncMock(
                return_value="**近期动态**\n\n- 客户发来了验收安排。\n- 建议查看原件确认时间。"
            )
            gateway.identify = AsyncMock(
                return_value=[
                    {
                        "name": "客户验收",
                        "summary": "收到项目验收安排，具体时间待确认。",
                        "todos": ["核对验收日期"],
                        "sources": ["1"],
                    }
                ]
            )
            jobs = WorkspaceJobs(
                reader,
                sync,
                OnlineAssistant(sync_repo, gateway, key, reader=reader),
                gateway,
                shared=SharedProjects(sync_repo, key),
                sharing_tenants=frozenset([alice["tenant_id"]]),
                sending_tenants=frozenset([alice["tenant_id"]]),
                ocr_tenants=frozenset([alice["tenant_id"]]),
                ocr=OcrConfig("https://parsecore.invalid", "synthetic"),
            )
        app = build_app(
            core, reader, tenants, public_origin="https://host.test", gateway=gateway, jobs=jobs
        )
        await stack.enter_async_context(app.router.lifespan_context(app))
        web = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://host.test")
        )
        assert (await web.get("/v1/session", headers=headers(alice))).status_code == 403
        with platform.state.SessionLocal() as db:
            if not db.get(AppModule, "mailhub"):
                db.add(AppModule(app_id="mailhub", name="MailHub", manifest_json=manifest))
                db.flush()
            for who in (alice, bob):
                db.add(TenantApp(app_id="mailhub", tenant_id=who["tenant_id"]))
            db.add(TenantMember(tenant_id=alice["tenant_id"], user_id=bob["user_id"], role="admin"))
            db.commit()

        switched = await auth.post(
            "/auth/switch-tenant", headers=headers(bob), json={"tenant_id": alice["tenant_id"]}
        )
        assert switched.status_code == 200
        team = switched.json()
        assert team["user_id"] == bob["user_id"] and team["tenant_id"] == alice["tenant_id"]
        assert (await web.get("/v1/session", headers=headers(team))).status_code == 403
        with platform.state.SessionLocal() as db:
            for identity in (alice, bob, team):
                db.add(
                    UserAppGrant(
                        app_id="mailhub",
                        tenant_id=identity["tenant_id"],
                        user_id=identity["user_id"],
                        granted_by_user_id=bob["user_id"] if identity is bob else alice["user_id"],
                    )
                )
            db.commit()

        if jobs:
            tenant = alice["tenant_id"]
            operation = "model_gateway.complete"
            grant = await auth.post(
                "/integration-grants",
                headers=headers(alice),
                json={
                    "tenant_id": tenant,
                    "product_id": "mailhub",
                    "adapter_id": "online",
                    "display_name": "MailHub",
                    "mode": "mode_a",
                    "agentctl": {
                        "platform_scopes": ["agentctl.token.exchange"],
                        "scopes": [operation],
                        "allowed_operations": [operation],
                        "tenant_id": tenant,
                    },
                },
            )
            grant.raise_for_status()
            info = grant.json()
            exchange = await auth.post(
                f"/integration-grants/{info['grant_id']}/redeem",
                json={
                    "one_time_code": info["one_time_code"],
                    "adapter_id": "online",
                    "environment": "test",
                },
            )
            exchange.raise_for_status()
            credential = exchange.json()
            connection_config = AgentctlProductConnection(
                credential["connection_id"],
                "mailhub",
                credential["platform_service_account"]["token"],
                (operation,),
                operation,
            )
            gateway.identities.return_value = {
                tenant: AsyncAgentctlIdentity(core, connection_config)
            }
        try:
            for identity, address in ((alice, "alice"), (bob, "bob"), (team, "team")):
                connection = await writer.save_connection(
                    MailboxConnection(
                        connection_id=uuid4(),
                        tenant_id=identity["tenant_id"],
                        subject_id=identity["user_id"],
                        provider=ProviderName.IMAP_SMTP,
                        status=ConnectionStatus.ACTIVE,
                        email_address=f"{address}@example.com",
                        credential_ref="vault://synthetic/never-return",
                    )
                )
                thread = MailThread(
                    uuid4(),
                    identity["tenant_id"],
                    connection.connection_id,
                    address,
                    address,
                    (connection.email_address,),
                    utc_now(),
                )
                await writer.save_thread(thread)
                await writer.save_message(
                    MailMessageProjection(
                        uuid4(),
                        identity["tenant_id"],
                        connection.connection_id,
                        thread.thread_id,
                        address,
                        None,
                        "sender@example.org",
                        (connection.email_address,),
                        address,
                        utc_now(),
                        body_object_ref="object://not-exposed",
                        content_sha256="1" * 64,
                    )
                )
            privileged = build_app(core, writer, tenants, public_origin="https://host.test")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=privileged), base_url="https://host.test"
            ) as wrong_role:
                assert (await wrong_role.get("/readyz")).status_code == 503
                assert (
                    await wrong_role.get("/v1/mail/connections", headers=headers(alice))
                ).status_code == 503
        finally:
            await writer.dispose()

        assert (await web.get("/readyz")).status_code == 200
        await check_app(app, "https://host.test")

        async def read(identity, name):
            result = await web.get("/v1/mail/connections", headers=headers(identity))
            assert result.status_code == 200, result.text
            rows = result.json()["data"]
            assert [row["email_address"] for row in rows] == [f"{name}@example.com"]
            expected = {"connection_id", "email_address", "provider", "status"}
            if jobs:
                expected.add("sync")
            assert set(rows[0]) == expected
            result = await web.get("/v1/mail/messages", headers=headers(identity))
            assert result.status_code == 200, result.text
            assert [m["subject"] for m in result.json()["data"]] == [name]
            assert "not-exposed" not in result.text

        await asyncio.gather(read(alice, "alice"), read(team, "team"), read(bob, "bob"))
        if os.getenv("MAILHUB_CHECK_BROWSER") == "1":
            browser_invite = await auth.post(
                f"/tenants/{alice['tenant_id']}/invitations",
                headers=headers(alice),
                json={"email": "browser@example.com", "role": "member"},
            )
            browser_invite.raise_for_status()
            with (
                patch("smtplib.SMTP_SSL") as smtp,
                patch(
                    "ocr._recognize",
                    new=AsyncMock(return_value={"status": "extracted", "text": "附件测试内容"}),
                ) as recognize,
            ):
                await _chrome(
                    app,
                    password,
                    alice["tenant_id"],
                    bool(jobs),
                    browser_invite.json()["invite_url"],
                )
                if jobs:
                    smtp.return_value.__enter__.return_value.send_message.assert_called_once()
                    recognize.assert_awaited_once()
        await _browser_flow(app, auth, platform, alice, bob, password)
        principal, subjects = gateway.summarize.await_args.args
        assert principal.user_id == bob["user_id"] and principal.tenant_id == alice["tenant_id"]
        assert subjects == ["team"]
        with platform.state.SessionLocal() as db:
            member = (
                db.query(TenantMember)
                .filter_by(tenant_id=team["tenant_id"], user_id=bob["user_id"])
                .one()
            )
            member.status = "disabled"
            db.commit()
        assert (await web.get("/v1/mail/connections", headers=headers(team))).status_code == 403
        await read(bob, "bob")
        # Simulate a separate administrator process without touching Core's in-process cache.
        with platform.state.SessionLocal() as db:
            module = (
                db.query(TenantApp).filter_by(tenant_id=bob["tenant_id"], app_id="mailhub").one()
            )
            module.status = "disabled"
            db.commit()
        assert (await web.get("/v1/session", headers=headers(bob))).status_code == 403
        await read(alice, "alice")
        with platform.state.SessionLocal() as db:
            grant = (
                db.query(UserAppGrant)
                .filter_by(tenant_id=alice["tenant_id"], user_id=alice["user_id"], app_id="mailhub")
                .one()
            )
            grant.status = "revoked"
            db.commit()
        assert (await web.get("/v1/mail/connections", headers=headers(alice))).status_code == 403


async def _browser_flow(app, auth, platform, alice, bob, password):
    from zhiziagent_platform_core.models import User
    from zhiziagent_platform_core.security import (
        generate_totp_code,
        generate_totp_secret,
    )

    origin = "https://host.test"
    token = generate_totp_secret()
    with platform.state.SessionLocal() as db:
        user = db.get(User, bob["user_id"])
        user.mfa_totp_secret = token
        user.mfa_totp_enabled_at = utc_now()
        db.commit()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=origin,
        headers={"Origin": origin, "X-MailHub-Client": "workspace"},
    ) as web:
        login = {"identifier": "bob@example.com", "password": password}
        assert (await web.post("/v1/auth/login", json=login)).status_code == 428
        login["totp_code"] = generate_totp_code(token)
        logged = await web.post("/v1/auth/login", json=login)
        assert logged.status_code == 200, logged.text
        assert "access_token" not in logged.text and password not in logged.text
        assert all(
            flag in logged.headers["set-cookie"]
            for flag in ["HttpOnly", "Secure", "SameSite=strict"]
        )
        assert logged.json()["tenant_id"] == bob["tenant_id"]
        assert len(logged.json()["workspaces"]) == 2
        assert (await web.get("/v1/account")).json() == logged.json()
        stale = {"X-MailHub-Session": logged.json()["session_key"]}
        original_sid = web.cookies["__Host-mailhub"]
        path = "/v1/mail/messages"
        assert (await web.get(path)).status_code == 409
        personal = (await web.get(path, headers=stale)).json()
        assert personal["data"][0]["subject"] == "bob" and not personal["can_summarize"]
        switched = await web.post(
            "/v1/auth/switch", headers=stale, json={"tenant_id": alice["tenant_id"]}
        )
        assert switched.status_code == 200, switched.text
        assert switched.json()["user_id"] == bob["user_id"]
        assert switched.json()["tenant_id"] == alice["tenant_id"]
        assert (await web.get(path, headers=stale)).status_code == 409
        assert (
            await web.get("/v1/account", headers={"Cookie": f"__Host-mailhub={original_sid}"})
        ).status_code == 401
        current = {"X-MailHub-Session": switched.json()["session_key"]}
        company = (await web.get(path, headers=current)).json()
        assert company["data"][0]["subject"] == "team" and company["can_summarize"]
        brief = "/v1/mail/digest"
        old_message = {"message_ids": [personal["data"][0]["message_id"]]}
        selected = {"message_ids": [company["data"][0]["message_id"]]}
        assert company["page"] == 1 and company["total"] == 1
        for term in ("%", "_", "TEAM"):
            result = await web.get(path, params={"q": term}, headers=current)
            assert result.json()["total"] == int(term == "TEAM")
        locate = await web.get(
            path, params={"locate": old_message["message_ids"][0]}, headers=current
        )
        assert locate.status_code == 404
        if company["can_assist"]:
            preview = {"project_id": "a" * 32, "name": "测试", "summary": "共享", "todos": []}
            for confirmed, expected in [(True, 409), (False, 403), ("true", 422)]:
                share = await web.post(
                    "/v1/assistant/share", headers=current, json={**preview, "confirmed": confirmed}
                )
                assert share.status_code == expected
        assert (await web.post(brief, headers=current, json=old_message)).status_code == 409
        assert (
            await web.post(
                "/v1/mail/organize", headers=current, json={**old_message, "text": "整理验收邮件"}
            )
        ).status_code == 409
        assert (
            await web.post("/v1/offline", headers=current, json={"enabled": "false"})
        ).status_code == 422
        forged = {**selected, "caller_user_id": alice["user_id"]}
        assert (await web.post(brief, headers=current, json=forged)).status_code == 422
        assert (await web.post(brief, headers=current, json=selected)).status_code == 200
        assert (await web.post("/v1/auth/logout", headers=current, json={})).status_code == 204
        assert (await web.get("/v1/account")).status_code == 401
        invited = await auth.post(
            f"/tenants/{alice['tenant_id']}/invitations",
            headers={"Authorization": "Bearer " + alice["access_token"]},
            json={"email": "new@example.com"},
        )
        assert invited.status_code == 201
        invitation = {
            "invitation": invited.json()["invite_url"],
            "password": password,
            "display_name": "New",
        }
        check = await web.post(
            "/v1/auth/invite/inspect", json={"invitation": invitation["invitation"]}
        )
        assert check.json() == {"organization": "Check alice", "account": "n***@example.com"}
        assert "set-cookie" not in check.headers
        joined = await web.post("/v1/auth/invite", json=invitation)
        assert joined.status_code == 200, joined.text
        assert joined.json()["tenant_id"] == alice["tenant_id"] and not joined.json()["enabled"]
        assert (
            await web.get(path, headers={"X-MailHub-Session": joined.json()["session_key"]})
        ).status_code == 403
        assert (await web.post("/v1/auth/invite", json=invitation)).status_code == 409
        grant_path = f"/tenants/{alice['tenant_id']}/apps/mailhub/grants/{joined.json()['user_id']}"
        admin = {"Authorization": "Bearer " + alice["access_token"]}
        member = {"X-MailHub-Session": joined.json()["session_key"]}
        grant = await auth.put(grant_path, headers=admin, json={})
        grant.raise_for_status()
        assert (await web.get("/v1/account")).json()["enabled"]
        assert (await web.get(path, headers=member)).json()["data"] == []
        if company["can_assist"]:
            assert (await web.get("/v1/mail/outbox", headers=member)).status_code == 403
            assert (
                await web.post(
                    "/v1/mail/send",
                    headers=member,
                    json={"preview_id": str(uuid4()), "confirmed": True},
                )
            ).status_code == 403
        assert (await auth.delete(grant_path, headers=admin)).status_code == 204
        assert (await web.get(path, headers=member)).status_code == 403


class _TestMailbox:
    def __init__(self, host, **kwargs):
        assert host == "imap.163.com"

    def read_new_headers(self, credentials, folder, *, validity, registered):
        assert folder == "INBOX"
        header = MessageHeader(
            1, 100, "项目验收安排", "sender@example.com", None, utc_now(), None, None
        )
        return HeaderDelta("10", () if 1 in registered else (header,), 1, 1, 0, 0)

    def fetch_by_uid(self, credentials, folder, validity, uid, *, max_bytes):
        assert (folder, validity, uid) == ("INBOX", "10", 1)
        message = EmailMessage()
        message.set_content("请核对下周的项目验收安排。")
        message.add_attachment("需准备验收清单。", filename="checklist.txt")
        message.add_attachment(
            b"\x89PNG\r\n\x1a\nexample", maintype="image", subtype="png", filename="scan.png"
        )
        return message.as_bytes()


async def _chrome(app, password, target, extended, invitation):
    """Bridge Chrome to this in-memory ASGI fixture without publishing a test listener."""
    proc = await asyncio.create_subprocess_exec(
        "node",
        str(Path(__file__).with_name("browser_check.cjs")),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )

    async def send(obj):
        proc.stdin.write(json.dumps(obj).encode() + b"\n")
        await proc.stdin.drain()

    try:
        await send(
            {"password": password, "target": target, "extended": extended, "invitation": invitation}
        )
        async with asyncio.timeout(60):
            while line := await proc.stdout.readline():
                request = json.loads(line)
                # Each request gets a fresh client. Only Chrome manages its cookies.
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="https://host.test"
                ) as bridge:
                    result = await bridge.request(**request)
                    await send(
                        {
                            "status": result.status_code,
                            "headers": dict(result.headers),
                            "body": result.text,
                        }
                    )
            assert await proc.wait() == 0
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
