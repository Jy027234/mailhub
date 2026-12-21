"""Platform Core boundary for the same UI and application used by the desktop."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from zhiziagent_core_sdk import AsyncCoreClient, CoreSDKError

from local_host.mail_outbox import MAX_DRAFT_REQUEST_BYTES
from local_host.screening_routes import COOKIE, sign_token
from browser_auth import BrowserSessions, core_error
from egress import validate_request, install_network_policy
from runtimes import Workspaces, browser_request, owner_of, permits
from workbuddy import workbuddy_router


class Consent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool
    persistent: bool = False


def create_app():
    os.umask(0o077)
    install_network_policy()
    conf = json.loads(Path(os.environ["MAILHUB_HOSTED_CONFIG"]).read_text())
    origin = conf["origin"]
    if not origin.startswith("https://") or not conf["tenants"]:
        raise ValueError("invalid hosted configuration")
    core = AsyncCoreClient(
        base_url=conf["core"],
        timeout_seconds=6,
        transport=httpx.AsyncHTTPTransport(trust_env=False),
    )
    browser = BrowserSessions(core, frozenset(conf["tenants"]), origin)
    os.environ["MAILHUB_PARSECORE_SOCKET"] = "/run/parser/worker.sock"
    if conf["model"].get("mode") == "agentctl":
        if not all(url.startswith("https://") for url in (conf["core"], conf["model"]["base_url"])):
            raise ValueError("delegated services require HTTPS")
    else:
        os.environ["MAILHUB_FAST_JSON_ENDPOINT"] = conf["model"]["base_url"]
    workspaces = Workspaces(
        browser, Path(conf["data"]), bytes.fromhex(conf["key"]), conf["model"], conf["tenants"]
    )
    for entry in conf.get("integrations", []):
        owner = entry["tenant"], entry["subject"]
        if owner[0] not in browser.tenants or not owner[1] or owner in workspaces.integrations:
            raise ValueError("invalid integrations owner")
        values = {
            "MAILHUB_" + key.upper(): entry[key]
            for key in ("wecom_token", "dingtalk_token", "dingtalk_secret", "research_feeds")
            if entry.get(key)
        }
        if entry.get("knowledge"):
            values["MAILHUB_KNOWLEDGE_DIR"] = "/srv/knowledge/" + workspaces.derive(
                owner, "storage"
            )
        workspaces.integrations[owner] = values
    return build_app(browser, workspaces, Path(conf["web"]))


def build_app(browser, workspaces, web):
    html = (web / "index.html").read_text(encoding="utf-8")
    if "<head>" not in html:
        raise ValueError("workspace HTML missing")
    html = html.replace("<head>", '<head><meta name="mailhub-hosted" content="1">', 1)

    @asynccontextmanager
    async def lifespan(app):
        stopping = asyncio.Event()
        task = asyncio.create_task(workspaces.run(stopping))
        try:
            yield
        finally:
            # A workspace removed by the poller may still be draining its outbox.
            # Let its context exit finish before closing the remaining workspaces.
            stopping.set()
            workspaces.wake.set()
            try:
                await task
            finally:
                try:
                    await workspaces.close()
                finally:
                    await browser.core.aclose()

    app = FastAPI(
        lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False
    )
    app.include_router(browser.router())
    app.mount("/workspace/assets", StaticFiles(directory=web / "assets"))

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.exception_handler(CoreSDKError)
    async def platform_error(request, exc):
        err = core_error(exc)
        return JSONResponse({"detail": err.detail}, status_code=err.status_code)

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; connect-src 'self'; frame-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            }
        )
        if (
            request.url.path in ("/v1/auth/logout", "/v1/auth/switch")
            and response.status_code < 300
        ):
            workspaces.wake.set()
        return response

    @app.get("/workspace/")
    async def page():
        return HTMLResponse(html)

    @app.get("/readyz")
    async def ready():
        return {"status": "ready"}

    @app.get("/v1/account")
    async def account(request: Request):
        session = browser.current(request, check_key=False)
        profile = await browser.profile(session)
        user = await browser.identify(session)
        profile["enabled"] = (
            profile["enabled"] and permits(user, "mail.read") and permits(user, "mail.connect")
        )
        return profile

    async def principal(request, *, with_permissions=False):
        if request.headers.getlist("x-mailhub-client") != ["workspace"]:
            raise HTTPException(403, "invalid_client")
        if request.method != "GET" and request.headers.getlist("origin") != [browser.origin]:
            raise HTTPException(403, "invalid_origin")
        session = browser.current(request)
        user = await browser.identify(session)
        if "/management/" in request.url.path and not permits(user, "mail.execute"):
            raise HTTPException(403, "mail_execute_required")
        if browser.current(request) is not session:
            raise HTTPException(409, "session_changed")
        owner = owner_of(user, browser.tenants)
        return (owner, permits(user, "mail.execute")) if with_permissions else owner

    @app.get("/v1/offline")
    async def offline(request: Request):
        owner = await principal(request)
        return dict(
            enabled=owner in workspaces.grants(),
            available=await workspaces.delegated(owner),
            expires_at=None,
        )

    @app.post("/v1/offline")
    async def consent(request: Request, choice: Consent):
        owner = await principal(request)
        if choice.enabled and (not choice.persistent or not await workspaces.delegated(owner)):
            raise HTTPException(403, "offline_unavailable")
        if await principal(request) != owner:
            raise HTTPException(409, "session_changed")
        workspaces.consent(owner, choice.enabled)
        return dict(enabled=choice.enabled, available=True, expires_at=None)

    app.include_router(workbuddy_router(workspaces, principal))

    @app.api_route(
        "/api/workspace/{suffix:path}", methods=["GET", "POST", "PATCH", "DELETE", "PUT"]
    )
    async def workspace(request: Request, suffix: str):
        if (
            not suffix
            or any(part in ("", ".", "..", "session") for part in suffix.split("/"))
            or any(ch in suffix for ch in ("%", "\\", "#", "?"))
        ):
            raise HTTPException(404, "not_found")
        owner = await principal(request)
        path = "/api/workspace/" + suffix
        if workspaces.model.get("mode") == "agentctl" and suffix.split("/")[0] == "gateway":
            if (request.method, suffix) not in {
                ("GET", "gateway/profiles"),
                ("POST", "gateway/check"),
            }:
                raise HTTPException(403, "model_gateway_managed")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_DRAFT_REQUEST_BYTES:
                raise HTTPException(413, "payload_too_large")
            body.extend(chunk)
        await validate_request(
            path, request.method, bytes(body), integrations=workspaces.integrations.get(owner, {})
        )
        if await principal(request) != owner:
            raise HTTPException(409, "session_changed")
        async with workspaces.lease(owner) as local:
            secret = local.state.resume_screening.settings.service_token
            session = browser.current(request)
            if "cookie" not in session.internal:
                until = int(time.time() + session.expires - time.monotonic()) + 1
                session.internal["cookie"] = sign_token(secret, "session", until)
            cookie = session.internal["cookie"]
            token = browser_request.set(request)
            try:
                # A private in-process transport. No host port, browser assertions or
                # platform credentials are ever forwarded into a local workspace.
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=local, client=("127.0.0.1", 0)),
                    base_url="http://127.0.0.1",
                    trust_env=False,
                ) as client:
                    result = await client.request(
                        request.method,
                        path,
                        params=request.query_params.multi_items(),
                        headers={
                            "origin": "http://127.0.0.1",
                            "cookie": f"{COOKIE}={cookie}",
                            "content-type": "application/json",
                        },
                        content=bytes(body),
                    )
            finally:
                browser_request.reset(token)
            if await principal(request) != owner:
                raise HTTPException(409, "session_changed")
        safe_headers = {
            k: v
            for k, v in result.headers.items()
            if k in ("content-type", "content-disposition", "retry-after")
        }
        return Response(result.content, status_code=result.status_code, headers=safe_headers)

    return app
