"""Invitation-only MailHub workspace for a Platform Core deployment."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from asyncpg import PostgresError
from browser_auth import COOKIE, BrowserSessions, core_error
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from inbox import check_message_access, recent_messages
from mail_detail import MailDetail
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from mailhub.persistence.sqlalchemy import connections as connection_table
from ocr import extract_attachment
from pilot_gateway import PilotGateway
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from shared_projects import SharedProjects
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import RequestResponseEndpoint
from workspace_jobs import INTERVAL, WorkspaceJobs, can_connect, can_read
from zhiziagent_core_sdk import AsyncCoreClient, CoreSDKError, PlatformPrincipal

_DB_ERRORS = (SQLAlchemyError, PostgresError, OSError, TimeoutError)


class DigestSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_ids: list[UUID] = Field(min_length=1, max_length=50)


class OrganizeSelection(DigestSelection):
    text: str = Field(min_length=1, max_length=500)


class ProjectReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class ShareConfirmation(ProjectReview):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=4020)
    todos: list[str] = Field(max_length=160)
    confirmed: bool


class RevokeShare(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID


class BindMailbox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=512)


class MailboxTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connection_id: UUID


class OfflineConsent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class ComposeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=2000)


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connection_id: UUID
    action: Literal["compose", "reply", "forward"]
    message_id: UUID | None = None
    recipient: str = Field(max_length=254)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)


class Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: UUID
    confirmed: bool = Field(strict=True)


class MailConsultation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: UUID
    action: Literal["ask", "reply", "forward"]
    text: str = Field(default="", max_length=2000)


class AssistantAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "ask", "remember", "forget", "clear", "track", "pause", "update", "schedule", "dismiss"
    ]
    text: str = Field(default="", max_length=2000)


def _core_url(value: str) -> str:
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.port == 0
        or url.username is not None
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or not value.isascii()
        or any(c.isspace() or c in "\\%" for c in value)
    ):
        raise ValueError("mailhub_core_https_origin_required")
    return value.rstrip("/")


def _pilot_tenants(value: str) -> frozenset[str]:
    items = frozenset(part.strip() for part in value.split(","))
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", item) for item in items):
        raise ValueError("mailhub_pilot_tenants_invalid")
    return items


def create_app() -> FastAPI:
    tenants = _pilot_tenants(os.environ["MAILHUB_PILOT_TENANTS"])
    core = AsyncCoreClient(
        base_url=_core_url(os.environ["MAILHUB_CORE_URL"]),
        timeout_seconds=5,
        transport=httpx.AsyncHTTPTransport(trust_env=False),
    )
    repo = SqlAlchemyMailRepository.from_url(
        os.environ["MAILHUB_DATABASE_URL"],
        pool_pre_ping=True,
        pool_timeout=5,
        hide_parameters=True,
        connect_args={"timeout": 5, "command_timeout": 5},
    )
    gateway = PilotGateway(core, os.environ.get("MAILHUB_AGENTCTL_CONFIG"))
    config = os.environ.get("MAILHUB_SYNC_CONFIG")
    jobs = WorkspaceJobs.configured(config, repo, gateway) if config else None
    if jobs and not (jobs.sharing_tenants | jobs.sending_tenants | jobs.ocr_tenants) <= tenants:
        raise ValueError("mailhub_feature_tenant_not_invited")
    return build_app(
        core,
        repo,
        tenants,
        public_origin=os.environ["MAILHUB_PUBLIC_ORIGIN"],
        gateway=gateway,
        jobs=jobs,
    )


async def _check_database(repo: SqlAlchemyMailRepository, *, readiness: bool = False) -> None:
    # The online role must be subject to RLS even if a migration was missed.
    async with repo.engine.connect() as conn:
        active = await conn.scalar(
            text(
                "SELECT row_security_active('mail_connections'::regclass) "
                "AND NOT has_table_privilege('mail_connections', 'DELETE,TRUNCATE') "
                "AND NOT has_any_column_privilege('mail_connections', 'INSERT,UPDATE')"
            )
        )
        if not active:
            raise HTTPException(503, detail="mailhub_database_not_ready")
        await conn.execute(select(connection_table).limit(0))
        if readiness:
            await check_message_access(conn)
            await conn.execute(
                text(
                    "SELECT message_id, tenant_id, connection_id, subject, sender_address, "
                    "received_at, is_read, attachment_count, recipient_addresses "
                    "FROM mail_messages LIMIT 0"
                )
            )


def build_app(
    core: AsyncCoreClient,
    repo: SqlAlchemyMailRepository,
    tenants: frozenset[str],
    *,
    public_origin: str,
    gateway: PilotGateway | None = None,
    jobs: WorkspaceJobs | None = None,
) -> FastAPI:
    browser = BrowserSessions(core, tenants, _core_url(public_origin))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        worker = None
        try:
            if jobs:
                await _check_database(repo, readiness=True)
                await jobs.ready()
                worker = asyncio.create_task(jobs.run(browser))
            yield
        finally:
            browser.sessions.clear()
            if worker:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
            if jobs:
                await jobs.sync.repo.dispose()
            if gateway:
                await gateway.aclose()
            await core.aclose()
            await repo.dispose()

    app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
    app.include_router(browser.router())
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    @app.get("/workspace/")
    async def workspace_page() -> FileResponse:
        return FileResponse(static / "index.html")

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic's default response can echo passwords and invitations.
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.exception_handler(CoreSDKError)
    async def platform_error(_: Request, exc: CoreSDKError) -> JSONResponse:
        error = core_error(exc)
        return JSONResponse({"detail": error.detail}, status_code=error.status_code)

    async def database_error(_: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "mailhub_database_not_ready"}, status_code=503)

    for error_type in _DB_ERRORS:
        app.add_exception_handler(error_type, database_error)

    @app.get("/v1/account")
    async def account(request: Request) -> dict[str, Any]:
        return await browser.profile(browser.current(request, check_key=False))

    @app.middleware("http")
    async def prevent_caching(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        return response

    async def current_user(request: Request) -> PlatformPrincipal:
        # Never accept a proxy or browser's assertion of tenant, role or subject.
        if "x-mailhub-tenant" in request.headers or "x-mailhub-subject" in request.headers:
            raise HTTPException(400, detail="identity_headers_forbidden")
        if COOKIE in request.cookies:
            user = await browser.identify(browser.current(request))
        else:
            user = await bearer_user(request)
        if user.tenant_id not in tenants or "mailhub" not in user.apps:
            raise HTTPException(403, detail="mailhub_not_enabled")
        return user

    async def bearer_user(request: Request) -> PlatformPrincipal:
        auth = request.headers.getlist("authorization")
        scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
        if (
            scheme.lower() != "bearer"
            or not token
            or len(token) > 8192
            or not all(33 <= ord(c) <= 126 and c != "," for c in token)
        ):
            raise HTTPException(401, detail="user_session_required")
        return await core.introspect_user(token)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready() -> dict[str, str]:
        try:
            status = await core.request_json("GET", "/readyz", headers={})
            if status.get("status") != "ready":
                raise HTTPException(503, detail="platform_core_unavailable")
            await _check_database(repo, readiness=True)
            if jobs:
                await jobs.ready()
        except CoreSDKError:
            raise HTTPException(503, detail="platform_core_unavailable") from None
        except _DB_ERRORS:
            raise HTTPException(503, detail="mailhub_database_not_ready") from None
        return {"status": "ready"}

    @app.get("/v1/session")
    async def session(user: PlatformPrincipal = Depends(current_user)) -> dict[str, str]:
        return {"tenant_id": user.tenant_id, "user_id": user.user_id, "role": user.role}

    async def mail_reader(user: PlatformPrincipal = Depends(current_user)) -> PlatformPrincipal:
        if not can_read(user):
            raise HTTPException(403, detail="mail_read_required")
        try:
            await _check_database(repo)
        except _DB_ERRORS:
            raise HTTPException(503, detail="mailhub_database_not_ready") from None
        return user

    @app.get("/v1/mail/messages")
    async def messages(
        user: PlatformPrincipal = Depends(mail_reader),
        page: int = Query(1, ge=1),
        q: str = Query("", max_length=200),
        connection_id: UUID | None = None,
        locate: UUID | None = None,
    ) -> dict[str, object]:
        try:
            result = await recent_messages(
                repo, user, page=page, q=q, connection_id=connection_id, locate=locate
            )
            for row in result["data"]:
                row["can_open"] = bool(jobs and row["header_only"])
            return {
                **result,
                "can_summarize": bool(gateway and gateway.enabled(user)),
                "can_assist": bool(jobs and gateway and gateway.enabled(user)),
            }
        except _DB_ERRORS:
            raise HTTPException(503, detail="mailhub_database_not_ready") from None

    async def selected_subjects(
        body: DigestSelection, request: Request, user: PlatformPrincipal
    ) -> dict[str, str]:
        if not gateway or not gateway.enabled(user):
            raise HTTPException(403, "summary_disabled")
        session = browser.current(request)
        try:
            recent = await recent_messages(repo, user, message_ids=body.message_ids)
        except _DB_ERRORS:
            raise HTTPException(503, "mailhub_database_not_ready") from None
        # Never accept caller-provided subjects, prompts, or Agentctl identity fields.
        requested = {str(mid) for mid in body.message_ids}
        subjects = {
            row["message_id"]: row["subject"]
            for row in recent["data"]
            if row["message_id"] in requested
        }
        if len(subjects) != len(body.message_ids):
            raise HTTPException(409, "mail_selection_changed")
        if browser.current(request) is not session:
            raise HTTPException(409, "session_changed")
        return subjects

    async def verify_selection(
        body: DigestSelection, request: Request, user: PlatformPrincipal, subjects: dict[str, str]
    ) -> None:
        fresh = await current_user(request)
        if fresh.user_id != user.user_id or fresh.tenant_id != user.tenant_id:
            raise HTTPException(409, "session_changed")
        if not can_read(fresh):
            raise HTTPException(403, "summary_disabled")
        if await selected_subjects(body, request, fresh) != subjects:
            raise HTTPException(409, "mail_selection_changed")

    @app.post("/v1/mail/digest", dependencies=[Depends(browser.check_origin)])
    async def digest(
        body: DigestSelection, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, object]:
        if not gateway:
            raise HTTPException(403, "summary_disabled")
        subjects = await selected_subjects(body, request, user)
        summary = await gateway.summarize(user, list(subjects.values()))
        await verify_selection(body, request, user, subjects)
        return {"text": summary, "count": len(subjects)}

    @app.post("/v1/mail/organize", dependencies=[Depends(browser.check_origin)])
    async def organize(
        body: OrganizeSelection, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, object]:
        if not gateway:
            raise HTTPException(403, "summary_disabled")
        subjects = await selected_subjects(body, request, user)
        groups = await gateway.organize(user, subjects, body.text)
        await verify_selection(body, request, user, subjects)
        return {"groups": groups}

    @app.get("/v1/mail/connections")
    async def connections(user: PlatformPrincipal = Depends(mail_reader)) -> dict[str, object]:
        try:
            rows = await repo.list_connections(tenant_id=user.tenant_id, subject_id=user.user_id)
        except _DB_ERRORS:
            raise HTTPException(503, detail="mailhub_database_not_ready") from None
        if any(row.tenant_id != user.tenant_id or row.subject_id != user.user_id for row in rows):
            raise HTTPException(503, detail="mailhub_scope_mismatch")
        states = await jobs.sync.states(user) if jobs else {}
        return {
            "can_bind": bool(jobs and can_connect(user)),
            "can_send": bool(jobs and jobs.can_send(user)),
            "can_ocr": bool(jobs and jobs.can_ocr(user)),
            "sync_interval_seconds": INTERVAL if jobs else 0,
            "data": [
                {
                    "connection_id": str(row.connection_id),
                    "email_address": row.email_address,
                    "provider": row.provider.value,
                    "status": row.status.value,
                    **({"sync": states.get(str(row.connection_id))} if jobs else {}),
                }
                for row in rows
            ],
        }

    mutations = [Depends(browser.check_origin)]

    def workspace(
        request: Request, *, connect: bool = False, sending: bool = False
    ) -> tuple[WorkspaceJobs, Callable[[], Awaitable[None]]]:
        if not jobs:
            raise HTTPException(403, "workspace_feature_disabled")
        sid = request.cookies.get(COOKIE, "")
        session = browser.current(request)
        active = jobs

        async def recheck() -> None:
            fresh = await active.authorize(browser, sid, session, connect=connect)
            if sending and not active.can_send(fresh):
                raise HTTPException(403, "mail_send_disabled")

        return active, recheck

    @app.post("/v1/mail/messages/{message_id}/attachments/{index}/ocr", dependencies=mutations)
    async def recognize(
        message_id: UUID,
        index: int,
        request: Request,
        user: PlatformPrincipal = Depends(mail_reader),
    ) -> dict[str, Any]:
        active, recheck = workspace(request)
        if not active.can_ocr(user):
            raise HTTPException(403, "ocr_disabled")
        return await extract_attachment(
            MailDetail(active.sync), user, message_id, index, recheck, active.ocr
        )

    @app.post("/v1/mail/preview", dependencies=mutations)
    async def preview(
        body: Envelope, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request, sending=True)
        if not active.outbox or not active.can_send(user):
            raise HTTPException(403, "mail_send_disabled")
        return await active.outbox.prepare(
            user, **body.model_dump(), session_id=request.cookies[COOKIE], recheck=recheck
        )

    @app.post("/v1/mail/send", dependencies=mutations)
    async def confirm_delivery(
        body: Delivery, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request, sending=True)
        if not active.outbox or not active.can_send(user):
            raise HTTPException(403, "mail_send_disabled")
        if not body.confirmed:
            raise HTTPException(422, "confirmation_required")
        return await active.outbox.send(
            user, preview_id=body.preview_id, session_id=request.cookies[COOKIE], recheck=recheck
        )

    @app.get("/v1/mail/outbox")
    async def delivery_history(
        request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request, sending=True)
        if not active.outbox or not active.can_send(user):
            raise HTTPException(403, "mail_send_disabled")
        rows = await active.outbox.history(user)
        await recheck()
        return {"data": rows}

    @app.get("/v1/mail/messages/{message_id}")
    async def open_message(
        message_id: UUID, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request)
        return await MailDetail(active.sync).read(user, message_id, recheck)

    @app.get("/v1/mail/messages/{message_id}/original")
    async def download_original(
        message_id: UUID, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> Response:
        active, recheck = workspace(request)
        raw = await MailDetail(active.sync).raw(user, message_id, recheck)
        return Response(
            content=raw,
            media_type="message/rfc822",
            headers={"Content-Disposition": f'attachment; filename="mail-{message_id}.eml"'},
        )

    @app.post("/v1/mail/compose", dependencies=mutations)
    async def compose(
        body: ComposeRequest, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, str]:
        if not gateway or not gateway.enabled(user):
            raise HTTPException(403, "assistant_disabled")
        session = browser.current(request)
        draft = await gateway.compose(user, body.text)
        fresh = await current_user(request)
        if (
            browser.current(request) is not session
            or user.user_id != fresh.user_id
            or user.tenant_id != fresh.tenant_id
        ):
            raise HTTPException(409, "session_changed")
        if not can_read(fresh) or not gateway.enabled(fresh):
            raise HTTPException(403, "assistant_disabled")
        return {"text": draft}

    @app.post("/v1/mail/consult", dependencies=mutations)
    async def consult(
        body: MailConsultation, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, str]:
        active, recheck = workspace(request)
        if not active.gateway.enabled(user):
            raise HTTPException(403, "assistant_disabled")
        if body.action == "ask" and not body.text.strip():
            raise HTTPException(422, "invalid_question")
        detail = MailDetail(active.sync)
        mail = await detail.read(user, body.message_id, recheck)
        answer = await active.gateway.consult(user, mail, body.action, body.text)
        await recheck()
        await detail.ensure_visible(user, body.message_id)
        return {"text": answer}

    @app.get("/v1/offline")
    async def offline_status(
        request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        if not jobs:
            return {"available": False, "enabled": False, "expires_at": None}
        active, recheck = workspace(request)
        status = await active.offline.status(user)
        await recheck()
        return status

    @app.post("/v1/offline", dependencies=mutations)
    async def offline_consent(
        body: OfflineConsent, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request, connect=body.enabled)
        await recheck()
        return await active.offline.set_enabled(user, body.enabled, recheck)

    @app.post("/v1/mail/bind", dependencies=mutations)
    async def bind(
        body: BindMailbox, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request, connect=True)
        await recheck()
        return await active.sync.bind(user, body.email, body.password.get_secret_value(), recheck)

    @app.post("/v1/mail/sync", dependencies=mutations)
    async def sync_mail(
        body: MailboxTarget, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request, connect=True)
        await recheck()
        return await active.sync.sync(user, body.connection_id, recheck)

    @app.post("/v1/mail/disconnect", dependencies=mutations)
    async def disconnect(
        body: MailboxTarget, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, bool]:
        active, recheck = workspace(request, connect=True)
        await recheck()
        await active.sync.disconnect(user, body.connection_id)
        return {"disconnected": True}

    @app.get("/v1/assistant")
    async def assistant_state(
        request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, _ = workspace(request)
        if not active.gateway.enabled(user):
            raise HTTPException(403, "assistant_disabled")
        return {**await active.assistant.state(user), "can_share": active.can_share(user)}

    def sharing(active: WorkspaceJobs, user: PlatformPrincipal) -> SharedProjects:
        if active.shared is None or not active.can_share(user):
            raise HTTPException(403, "mailhub_sharing_disabled")
        return active.shared

    @app.get("/v1/assistant/shared")
    async def shared_projects(
        request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request)
        result = await sharing(active, user).list(user)
        await recheck()
        return {"data": result}

    @app.post("/v1/assistant/share", dependencies=mutations)
    async def share_project(
        body: ShareConfirmation, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request)
        store = sharing(active, user)
        if not body.confirmed or not active.gateway.enabled(user):
            raise HTTPException(403, "mailhub_sharing_disabled")
        await recheck()
        state = await active.assistant.state(user)
        project = next((p for p in state["projects"] if p["id"] == body.project_id), None)
        # A background update between preview and confirmation must require a new preview.
        if not project or any(project[k] != getattr(body, k) for k in ("name", "summary", "todos")):
            raise HTTPException(409, "mailhub_share_changed")
        await store.publish(user, project, recheck)
        return await shared_projects(request, user)

    @app.post("/v1/assistant/revoke", dependencies=mutations)
    async def revoke_share(
        body: RevokeShare, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request)
        await sharing(active, user).revoke(user, body.id, recheck)
        return await shared_projects(request, user)

    @app.post("/v1/assistant/review", dependencies=mutations)
    async def review(
        body: ProjectReview, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, str]:
        active, recheck = workspace(request)
        if not active.gateway.enabled(user):
            raise HTTPException(403, "assistant_disabled")

        async def selected_project() -> dict[str, Any]:
            await recheck()
            state = await active.assistant.state(user)
            for item in state["projects"]:
                if item["id"] == body.project_id:
                    return item
            raise HTTPException(404, "mailhub_project_missing")

        project = await selected_project()
        result = await active.gateway.review(user, project)
        if await selected_project() != project:
            raise HTTPException(409, "mail_selection_changed")
        return result

    @app.post("/v1/assistant", dependencies=mutations)
    async def assistant_action(
        body: AssistantAction, request: Request, user: PlatformPrincipal = Depends(mail_reader)
    ) -> dict[str, Any]:
        active, recheck = workspace(request)
        if not active.gateway.enabled(user):
            raise HTTPException(403, "assistant_disabled")
        items = []
        if body.action in {"ask", "track", "update"}:
            items = (await recent_messages(repo, user))["data"]
        await recheck()
        result = await active.assistant.act(user, body.action, body.text, items, recheck)
        await recheck()
        return {**result, "can_share": active.can_share(user)}

    return app
