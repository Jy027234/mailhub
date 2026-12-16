"""Single-process pilot sessions. Core credentials never reach browser JavaScript."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from zhiziagent_core_sdk import AsyncCoreClient, CoreSDKError, PlatformPrincipal

COOKIE = "__Host-mailhub"
SESSION_LIMIT = 1024


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str = Field(min_length=1, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)
    totp_code: str | None = Field(None, pattern=r"^[0-9]{6}$")


class InvitationCode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invitation: str = Field(min_length=1, max_length=2048)


class Invitation(InvitationCode):
    display_name: str | None = Field(None, max_length=120)
    password: SecretStr = Field(min_length=8, max_length=1024)
    totp_code: str | None = Field(None, pattern=r"^[0-9]{6}$")


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = Field(min_length=1, max_length=128)


class Identity(BaseModel):
    id: str
    display_name: str


class Workspace(BaseModel):
    id: str
    name: str
    status: str


class Profile(BaseModel):
    user: Identity
    current_tenant: Workspace
    memberships: list[Workspace]


@dataclass(frozen=True, slots=True)
class Session:
    token: str = field(repr=False)
    user_id: str
    tenant_id: str
    expires: float
    key: str = field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)
    internal: dict[str, str] = field(default_factory=dict, repr=False, compare=False)


def _invitation_code(value: str) -> str:
    # Extract only the code. Never fetch a URL supplied by the user.
    value = value.strip()
    if value.startswith("https://"):
        try:
            codes = parse_qs(urlsplit(value).query, max_num_fields=8).get("invite", [])
        except ValueError:
            codes = []
        value = codes[0] if len(codes) == 1 else ""
    if not re.fullmatch(r"zap_inv_[A-Za-z0-9_-]{43}", value):
        raise HTTPException(422, "invalid_invitation")
    return value


def core_error(exc: CoreSDKError) -> HTTPException:
    if exc.code == "platform_user_session_inactive":
        return HTTPException(401, "user_session_invalid")
    errors = {
        400: (422, "invalid_request"),
        401: (401, "user_session_invalid"),
        403: (403, "membership_required"),
        404: (409, "invitation_unavailable"),
        409: (409, "invitation_unavailable"),
        410: (409, "invitation_unavailable"),
        422: (422, "invalid_request"),
        428: (428, "totp_required"),
        429: (429, "rate_limited"),
    }
    status, code = errors.get(exc.status_code or 0, (503, "platform_core_unavailable"))
    return HTTPException(status, code)


class BrowserSessions:
    def __init__(self, core: AsyncCoreClient, tenants: frozenset[str], origin: str):
        self.core = core
        self.tenants = tenants
        self.origin = origin
        self.sessions: dict[str, Session] = {}

    def current(self, request: Request, *, check_key: bool = True) -> Session:
        if "authorization" in request.headers:
            raise HTTPException(400, "ambiguous_identity")
        sid = request.cookies.get(COOKIE, "")
        session = self.sessions.get(sid)
        if not session or session.expires <= monotonic():
            self.sessions.pop(sid, None)
            raise HTTPException(401, "user_session_required")
        if check_key and request.headers.getlist("x-mailhub-session") != [session.key]:
            raise HTTPException(409, "session_changed")
        return session

    async def identify(self, session: Session) -> PlatformPrincipal:
        user = await self.core.introspect_user(session.token)
        if user.user_id != session.user_id or user.tenant_id != session.tenant_id:
            raise HTTPException(401, "user_session_invalid")
        return user

    async def profile(self, session: Session) -> dict[str, Any]:
        user = await self.identify(session)
        data = await self.core.request_json(
            "GET", "/auth/me", headers={"Authorization": "Bearer " + session.token}
        )
        try:
            me = Profile.model_validate(data)
        except ValidationError:
            raise HTTPException(503, "platform_core_unavailable") from None
        if me.user.id != user.user_id or me.current_tenant.id != user.tenant_id:
            raise HTTPException(503, "platform_core_unavailable")
        return {
            "user_id": user.user_id,
            "tenant_id": user.tenant_id,
            "display_name": me.user.display_name,
            "tenant_name": me.current_tenant.name,
            "role": user.role,
            "enabled": user.tenant_id in self.tenants and "mailhub" in user.apps,
            "workspaces": [
                {"id": item.id, "name": item.name}
                for item in me.memberships
                if item.id in self.tenants and item.status == "active"
            ],
            "session_key": session.key,
        }

    async def start(
        self,
        request: Request,
        response: Response,
        issued: dict[str, Any],
        *,
        target: str | None = None,
        previous: Session | None = None,
    ) -> dict[str, Any]:
        token, lifetime = issued.get("access_token"), issued.get("expires_in")
        uid, tid = issued.get("user_id"), issued.get("tenant_id")
        if (
            not isinstance(token, str)
            or not token
            or not token.isascii()
            or not token.isprintable()
            or type(lifetime) is not int
            or lifetime < 1
            or not isinstance(uid, str)
            or not isinstance(tid, str)
            or (target is not None and target != tid)
            or (previous is not None and previous.user_id != uid)
        ):
            raise HTTPException(503, "platform_core_unavailable")
        ttl = min(lifetime, 8 * 3600)
        session = Session(token, uid, tid, monotonic() + ttl)
        profile = await self.profile(session)
        if previous is not None and self.current(request) is not previous:
            raise HTTPException(409, "session_changed")
        now = monotonic()
        for key in [k for k, v in self.sessions.items() if v.expires <= now]:
            self.sessions.pop(key)
        self.sessions.pop(request.cookies.get(COOKIE, ""), None)
        if len(self.sessions) >= SESSION_LIMIT:
            raise HTTPException(503, "session_capacity_reached")
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = session
        response.set_cookie(COOKIE, sid, max_age=ttl, secure=True, httponly=True, samesite="strict")
        return profile

    def check_origin(self, request: Request) -> None:
        if (
            request.headers.getlist("origin") != [self.origin]
            or request.headers.getlist("x-mailhub-client") != ["workspace"]
            or request.headers.get("content-type", "").split(";")[0].strip() != "application/json"
            or "authorization" in request.headers
        ):
            raise HTTPException(403, "invalid_origin")

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/v1/auth", dependencies=[Depends(self.check_origin)])

        @router.post("/login")
        async def login(body: Login, request: Request, response: Response) -> dict[str, Any]:
            issued = await self.core.request_json(
                "POST",
                "/auth/login",
                headers={},
                json={
                    "identifier": body.identifier.strip(),
                    "password": body.password.get_secret_value(),
                    "totp_code": body.totp_code,
                },
            )
            return await self.start(request, response, issued)

        async def invitation_info(body: InvitationCode) -> tuple[str, dict[str, Any]]:
            path = "/invitations/" + _invitation_code(body.invitation)
            info = await self.core.request_json("GET", path, headers={})
            target = info.get("tenant_id")
            if (
                not isinstance(target, str)
                or target not in self.tenants
                or info.get("status") != "pending"
            ):
                raise HTTPException(409, "invitation_unavailable")
            return path, info

        @router.post("/invite/inspect")
        async def inspect_invitation(body: InvitationCode) -> dict[str, str]:
            _, info = await invitation_info(body)
            name, address = info.get("tenant_name"), info.get("email")
            if not isinstance(name, str) or not isinstance(address, str) or "@" not in address:
                raise HTTPException(409, "invitation_unavailable")
            return {
                "organization": name,
                "account": address[:1] + "***@" + address.rsplit("@", 1)[1],
            }

        @router.post("/invite")
        async def invite(body: Invitation, request: Request, response: Response) -> dict[str, Any]:
            path, info = await invitation_info(body)
            target = info["tenant_id"]
            issued = await self.core.request_json(
                "POST",
                path + "/accept",
                headers={},
                json={
                    "display_name": body.display_name,
                    "password": body.password.get_secret_value(),
                    "totp_code": body.totp_code,
                },
            )
            return await self.start(request, response, issued, target=target)

        @router.post("/switch")
        async def switch(body: Switch, request: Request, response: Response) -> dict[str, Any]:
            old = self.current(request)
            if body.tenant_id not in self.tenants:
                raise HTTPException(403, "mailhub_not_enabled")
            issued = await self.core.request_json(
                "POST",
                "/auth/switch-tenant",
                headers={"Authorization": "Bearer " + old.token},
                json={"tenant_id": body.tenant_id},
            )
            return await self.start(request, response, issued, target=body.tenant_id, previous=old)

        @router.post("/logout", status_code=204)
        async def logout(request: Request, response: Response) -> None:
            sid = request.cookies.get(COOKIE, "")
            if sid in self.sessions:
                self.current(request)
                self.sessions.pop(sid)
            response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")

        return router
