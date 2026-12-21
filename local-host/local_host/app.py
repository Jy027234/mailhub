"""Local MailHub host application factory.

Runtime entrypoint lives in ``local_host.serve``; this module stays a pure
factory so contract tests can assemble the application with fixtures.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.util import find_spec
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from pathlib import Path

from local_host.config import HostSettings
from local_host.routes import build_routes
from local_host.stores import LocalStores
from local_host.resume_screening import ScreeningService
from local_host.organizer import Organizer
from local_host.personal import Personal
from local_host.screening_routes import build_screening_routes
from local_host.mail_outbox import MAX_DRAFT_REQUEST_BYTES, MailOutbox
from local_host.project_inbox import ProjectInbox
from local_host.project_store import ProjectError
from local_host.project_routes import platform_projects
from local_host.project_handoff import handoff_routes


def _is_draft_update(scope: Scope) -> bool:
    return scope.get("method") == "PATCH" and scope["path"].startswith(
        ("/api/workspace/outbox/", "/api/resume-screening/outbox/")
    )


class _DraftBodyLimit:
    """Bound draft uploads before JSON parsing, including streamed requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_draft_update(scope):
            return await self.app(scope, receive, send)

        size = 0

        async def bounded_receive() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > MAX_DRAFT_REQUEST_BYTES:
                raise HTTPException(
                    413, detail={"code": "mail_outbox_attachment_total_too_large"}
                )
            return message

        try:
            await self.app(scope, bounded_receive, send)
        except HTTPException as exc:
            if exc.status_code != 413:
                raise
            await JSONResponse(
                exc.detail, status_code=413, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)


def create_host_app(
    settings: HostSettings, stores: LocalStores, broker: Any
) -> FastAPI:
    screening = ScreeningService(settings, stores)
    organizer = Organizer(screening)
    outbox = MailOutbox(screening)
    projects = ProjectInbox(screening)
    # The reference host can serve its standalone mail APIs without the private SDK.
    # The desktop launcher verifies the pinned coordinator before starting the product.
    personal = Personal(screening, projects.tracker) if find_spec("agentctl") else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stores.initialize()
        screening.initialize()
        outbox.initialize()
        await broker.initialize()
        projects.initialize()
        if personal:
            personal.start()
        try:
            yield
        finally:
            if personal:
                await personal.close()
            await organizer.close()
            await projects.close()
            await outbox.close()
            await screening.close()

    host_app = FastAPI(
        title="MailHub Local Host (B4)", version="0.1.0", lifespan=lifespan
    )
    host_app.include_router(build_routes(settings, stores, broker))
    host_app.include_router(platform_projects(projects))
    if settings.ops_token or settings.ops_verify_key:
        host_app.include_router(handoff_routes(projects))
    host_app.state.project_inbox = projects
    host_app.state.personal = personal
    workspace = build_screening_routes(
        screening,
        outbox,
        prefix="",
        projects=projects,
        organizer=organizer,
        personal=personal,
    )
    host_app.include_router(workspace, prefix="/api/workspace")
    # Reuse the same chat lock and outbox, even for legacy callers.
    host_app.include_router(
        workspace, prefix="/api/resume-screening", include_in_schema=False
    )
    host_app.state.resume_screening = screening
    host_app.state.mail_outbox = outbox
    host_app.mount(
        "/workspace",
        StaticFiles(
            directory=Path(__file__).parent / "web_dist", html=True, check_dir=False
        ),
        name="workspace",
    )

    @host_app.exception_handler(ProjectError)
    async def project_error(_request: Request, exc: ProjectError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"code": exc.code})

    @host_app.exception_handler(HTTPException)
    async def http_error_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        code = detail.get("code") if isinstance(detail, dict) else "host_error"
        return JSONResponse(status_code=exc.status_code, content={"code": code})

    @host_app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> Any:
        if request.url.path.startswith(
            ("/api/resume-screening/", "/api/workspace/", "/v1/mail-host/projects")
        ):
            return JSONResponse(status_code=422, content={"code": "request_invalid"})
        return await request_validation_exception_handler(request, exc)

    @host_app.middleware("http")
    async def parse_json_body(request: Request, call_next: Any) -> Any:
        body = await request.body()
        if body and not _is_draft_update(request.scope):
            try:
                request.state.body = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                request.state.body = None
        else:
            request.state.body = None
        response = await call_next(request)
        if request.url.path.startswith(
            ("/api/resume-screening/", "/api/workspace/", "/v1/mail-host/projects")
        ):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    host_app.add_middleware(_DraftBodyLimit)
    return host_app
