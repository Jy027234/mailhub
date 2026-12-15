"""Loopback session boundary and product API; no service secrets in the browser."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import replace
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from mailhub.resumes.screening import Criteria
from local_host.resume_screening import ScreeningError, ScreeningService
from local_host.mail_chat import WorkspaceMailChat
from local_host.mail_outbox import MailOutbox
from local_host.project_inbox import ProjectInbox
from local_host.project_routes import project_routes
from local_host.screening_chat import ScreeningChat
from local_host.conversations import ConversationAction
from local_host.screening_mail import read_mail, raw_mail, present_message
from local_host.organizer import Organizer
from local_host.personal import Personal, Change

COOKIE = "mailhub_workspace"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def sign_token(secret: str, purpose: str, expires: int) -> str:
    body = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "purpose": purpose,
                    "expires": expires,
                    "nonce": secrets.token_urlsafe(24),
                }
            ).encode()
        )
        .decode()
        .rstrip("=")
    )
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + signature


def verify_token(secret: str, token: str, purpose: str) -> dict[str, Any]:
    try:
        body, signature = token.rsplit(".", 1)
        expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        value = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if value["purpose"] != purpose or value["expires"] < time.time():
            raise ValueError
        return value
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(401, detail={"code": "workspace_session_expired"}) from exc


class LoginBody(BaseModel):
    token: str = Field(min_length=20, max_length=2000)


class ConnectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email_address: str = Field(
        min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$"
    )
    authorization_code: str = Field(min_length=1, max_length=512)


class GatewayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(min_length=8, max_length=1000)
    model: str = Field(min_length=1, max_length=200)
    api_key: str = Field(default="", max_length=2000)


class ChatContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["organize"] | None = None
    organize_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    project_code: str | None = Field(
        default=None, pattern=r"^[A-Z0-9][A-Z0-9_-]{1,39}$"
    )
    outbox_id: str | None = Field(default=None, min_length=1, max_length=200)
    job_id: str | None = Field(default=None, min_length=1, max_length=200)


class ChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=2000)
    context: ChatContext | None = None
    conversation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class HistorySearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=140)


class SendMailBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class UpdateMailBody(SendMailBody):
    to: list[str] = Field(max_length=10)
    subject: str = Field(max_length=300)
    body_text: str = Field(max_length=20000)


def build_screening_routes(
    service: ScreeningService,
    outbox: MailOutbox,
    *,
    prefix: str = "/api/resume-screening",
    projects: ProjectInbox | None = None,
    organizer: Organizer | None = None,
    personal: Personal | None = None,
) -> APIRouter:
    router = APIRouter(prefix=prefix)
    organizer = organizer or Organizer(service)
    chat = ScreeningChat(
        service,
        WorkspaceMailChat(service, outbox, personal),
        projects,
        organizer,
        personal,
    )

    def local_request(request: Request) -> None:
        # Restrict this single-user reference workspace to its actual local audience.
        if (
            request.url.hostname not in LOOPBACK_HOSTS
            or not request.client
            or request.client.host not in LOOPBACK_HOSTS
        ):
            raise HTTPException(403, detail={"code": "workspace_loopback_required"})
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            expected = str(request.base_url).rstrip("/")
            if origin != expected:
                raise HTTPException(403, detail={"code": "workspace_origin_invalid"})

    def session(request: Request) -> None:
        local_request(request)
        verify_token(
            service.settings.service_token, request.cookies.get(COOKIE, ""), "session"
        )

    if projects:
        router.include_router(project_routes(projects), dependencies=[Depends(session)])

    def failure(exc: Exception) -> HTTPException:
        code = getattr(exc, "code", "mailbox_connection_failed")
        status = (
            409
            if code
            in {
                "screening_job_active",
                "mail_outbox_revision_conflict",
                "mail_outbox_not_editable",
                "mail_outbox_not_sendable",
                "mail_outbox_account_changed",
                "chat_busy",
                "personal_changed",
                "organize_busy",
                "chat_thread_changed",
            }
            else 404
            if code
            in {
                "screening_job_not_found",
                "screening_message_not_found",
                "mail_outbox_record_not_found",
                "chat_thread_not_found",
                "organize_not_found",
                "mail_outbox_item_not_found",
            }
            else 422
            if str(code).startswith(
                (
                    "chat_action_invalid",
                    "mail_outbox_recipient_",
                    "mail_outbox_subject_",
                    "mail_outbox_body_",
                    "mail_outbox_source_",
                    "mail_outbox_message_too_large",
                )
            )
            else 503
        )
        return HTTPException(status, detail={"code": str(code)})

    @router.post("/session")
    async def login(
        body: LoginBody, request: Request, response: Response
    ) -> dict[str, bool]:
        local_request(request)
        token = verify_token(service.settings.service_token, body.token, "launch")
        if not service.store.use_nonce(token["nonce"], token["expires"]):
            raise HTTPException(401, detail={"code": "workspace_login_used"})
        cookie = sign_token(
            service.settings.service_token, "session", int(time.time()) + 7 * 86400
        )
        response.set_cookie(
            COOKIE,
            cookie,
            httponly=True,
            samesite="strict",
            max_age=7 * 86400,
            path=request.url.path.rsplit("/", 1)[0],
            secure=False,
        )
        return {"authenticated": True}

    @router.get("/status", dependencies=[Depends(session)])
    async def status() -> dict[str, Any]:
        return {**service.status(), "assistant_available": personal is not None}

    @router.post("/connect", dependencies=[Depends(session)])
    async def connect(body: ConnectBody) -> dict[str, Any]:
        if any(record["status"] == "sending" for record in outbox.list()):
            raise HTTPException(409, detail={"code": "outbox_busy"})
        try:
            chat.require_idle()
            chat.conversations.current()
            return await service.connect(body.email_address, body.authorization_code)
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/gateway", dependencies=[Depends(session)])
    async def configure_gateway(body: GatewayBody) -> dict[str, Any]:
        if projects:
            projects.require_idle()
        if service.active_id():
            raise failure(ScreeningError("screening_job_active"))
        try:
            parsed = urlsplit(body.base_url)
        except ValueError:
            raise HTTPException(
                422, detail={"code": "model_gateway_url_invalid"}
            ) from None
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise HTTPException(422, detail={"code": "model_gateway_url_invalid"})
        previous = service.model_settings()
        key = body.api_key or (
            previous.ai_gateway_api_key
            if previous.ai_gateway_url == body.base_url
            else ""
        )
        if not key:
            raise HTTPException(422, detail={"code": "model_gateway_key_required"})
        candidate = replace(
            previous,
            ai_gateway_url=body.base_url,
            ai_gateway_model=body.model,
            ai_gateway_api_key=key,
        )
        try:
            candidate.validate()
        except ValueError:
            raise HTTPException(
                422, detail={"code": "model_gateway_configuration_invalid"}
            ) from None
        service.store.set_config(
            "gateway", {"base_url": body.base_url, "model": body.model, "api_key": key}
        )
        service.gateway = {"status": "unknown", "model": body.model, "code": None}
        return service.status()["gateway"]

    @router.post("/gateway/check", dependencies=[Depends(session)])
    async def check_gateway() -> dict[str, Any]:
        return await service.check_gateway()

    @router.get("/jobs", dependencies=[Depends(session)])
    async def jobs() -> dict[str, Any]:
        return {"items": [{**j, "results": []} for j in service.store.jobs()]}

    @router.get("/chat", dependencies=[Depends(session)])
    async def conversation() -> dict[str, Any]:
        return chat.snapshot()

    @router.post("/chat/history", dependencies=[Depends(session)])
    async def chat_history(body: HistorySearch) -> dict[str, Any]:
        return {"items": chat.conversations.list(body.query)}

    @router.post("/chat/manage", dependencies=[Depends(session)])
    async def manage_conversation(body: ConversationAction) -> dict[str, Any]:
        try:
            return chat.manage(body)
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/chat", dependencies=[Depends(session)])
    async def converse(body: ChatBody) -> dict[str, Any]:
        if not body.message.strip():
            raise HTTPException(422, detail={"code": "request_invalid"})
        try:
            result = await chat.send(
                body.message.strip(),
                body.context.model_dump(exclude_none=True) if body.context else None,
                conversation_id=body.conversation_id,
            )
            result["conversation"] = chat.snapshot()["conversation"]
            if "view" not in result:
                result["view"] = (
                    "screening" if result.get("job") else chat.snapshot()["view"]
                )
            return result
        except Exception as exc:
            raise failure(exc) from None

    if personal:

        @router.get("/assistant", dependencies=[Depends(session)])
        async def personal_dashboard():
            try:
                return personal.dashboard()
            except Exception as exc:
                raise failure(exc) from None

        @router.post("/assistant", dependencies=[Depends(session)])
        async def change_personal(body: Change):
            try:
                return await personal.change(body)
            except Exception as exc:
                raise failure(exc) from None

    @router.get("/organize/{job_id}", dependencies=[Depends(session)])
    async def organization(job_id: str) -> dict[str, Any]:
        try:
            return organizer.report(job_id)
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/organize/{job_id}/cancel", dependencies=[Depends(session)])
    async def cancel_organization(job_id: str) -> dict[str, Any]:
        try:
            return await organizer.cancel(job_id)
        except Exception as exc:
            raise failure(exc) from None

    @router.get(
        "/organize/{job_id}/messages/{result_id}", dependencies=[Depends(session)]
    )
    async def organization_message(job_id: str, result_id: str) -> dict[str, Any]:
        try:
            return await present_message(await organizer.original(job_id, result_id))
        except Exception as exc:
            raise failure(exc) from None

    @router.get(
        "/organize/{job_id}/messages/{result_id}/raw", dependencies=[Depends(session)]
    )
    async def organization_raw(job_id: str, result_id: str) -> Response:
        try:
            raw = await organizer.original(job_id, result_id)
        except Exception as exc:
            raise failure(exc) from None
        return Response(
            raw,
            media_type="message/rfc822",
            headers={
                "Content-Disposition": 'attachment; filename="mailhub-original.eml"'
            },
        )

    @router.get("/outbox", dependencies=[Depends(session)])
    async def outgoing_mail() -> dict[str, Any]:
        return {"items": outbox.list()}

    @router.get("/outbox/{outbox_id}", dependencies=[Depends(session)])
    async def outgoing_detail(outbox_id: str) -> dict[str, Any]:
        try:
            return outbox.get(outbox_id)
        except Exception as exc:
            raise failure(exc) from None

    @router.patch("/outbox/{outbox_id}", dependencies=[Depends(session)])
    async def update_outgoing(outbox_id: str, body: UpdateMailBody) -> dict[str, Any]:
        try:
            record = outbox.update(
                outbox_id, body.revision, body.to, body.subject, body.body_text
            )
            chat.select_mail(record)
            return record
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/outbox/{outbox_id}/send", dependencies=[Depends(session)])
    async def send_outgoing(outbox_id: str, body: SendMailBody) -> dict[str, Any]:
        try:
            record = await outbox.send(outbox_id, body.revision)
            chat.select_mail(record)
            return record
        except Exception as exc:
            raise failure(exc) from None

    @router.get(
        "/outbox/{outbox_id}/messages/{item_id}/raw", dependencies=[Depends(session)]
    )
    async def outgoing_original(outbox_id: str, item_id: str) -> Response:
        try:
            data = outbox.raw(outbox_id, item_id)
        except Exception as exc:
            raise failure(exc) from None
        return Response(
            data,
            media_type="message/rfc822",
            headers={
                "Content-Disposition": 'attachment; filename="mailhub-outgoing.eml"',
            },
        )

    @router.get("/jobs/{job_id}/messages/{result_id}", dependencies=[Depends(session)])
    async def full_mail(job_id: str, result_id: str) -> dict[str, Any]:
        try:
            return await read_mail(service, job_id, result_id)
        except Exception as exc:
            raise failure(exc) from None

    @router.get(
        "/jobs/{job_id}/messages/{result_id}/raw", dependencies=[Depends(session)]
    )
    async def original_mail(job_id: str, result_id: str) -> Response:
        try:
            data = await raw_mail(service, job_id, result_id)
        except Exception as exc:
            raise failure(exc) from None
        return Response(
            data,
            media_type="message/rfc822",
            headers={
                "Content-Disposition": 'attachment; filename="mailhub-original.eml"',
            },
        )

    @router.post("/jobs", dependencies=[Depends(session)])
    async def start(body: Criteria) -> dict[str, Any]:
        try:
            return await service.start(body)
        except Exception as exc:
            raise failure(exc) from None

    @router.get("/jobs/{job_id}", dependencies=[Depends(session)])
    async def job(job_id: str) -> dict[str, Any]:
        value = service.store.job(job_id)
        if value is None:
            raise failure(ScreeningError("screening_job_not_found"))
        return value

    @router.post("/jobs/{job_id}/cancel", dependencies=[Depends(session)])
    async def cancel(job_id: str) -> dict[str, Any]:
        try:
            return service.cancel(job_id)
        except ScreeningError as exc:
            raise failure(exc) from None

    @router.post("/jobs/{job_id}/retry", dependencies=[Depends(session)])
    async def retry(job_id: str) -> dict[str, Any]:
        try:
            return await service.retry(job_id)
        except Exception as exc:
            raise failure(exc) from None

    return router
