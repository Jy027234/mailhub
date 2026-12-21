"""Loopback session boundary and product API; no service secrets in the browser."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from mailhub.resumes.screening import Criteria
from local_host.gateway_profiles import gateway_routes
from local_host.resume_screening import ScreeningError, ScreeningService
from local_host.mail_chat import WorkspaceMailChat
from local_host.mail_actions import apply_steps
from local_host.mailbox_view import MailboxIndex, mailbox_routes
from local_host.selected_mail import MailSelection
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
    imap_host: str = Field(default="", max_length=253, pattern=r"^[A-Za-z0-9.-]+$")
    imap_port: int = Field(default=993, strict=True, ge=1, le=65535)
    smtp_host: str = Field(default="", max_length=253, pattern=r"^[A-Za-z0-9.-]+$")
    smtp_port: int = Field(default=465, strict=True, ge=1, le=65535)

    @model_validator(mode="after")
    def validate_servers(self) -> ConnectBody:
        if self.model_fields_set & {"imap_host", "smtp_host", "imap_port", "smtp_port"}:
            for host in (self.imap_host, self.smtp_host):
                if any(
                    not label
                    or len(label) > 63
                    or label.startswith("-")
                    or label.endswith("-")
                    for label in host.rstrip(".").split(".")
                ):
                    raise ValueError("invalid_mail_server")
        return self

    def servers(self) -> dict[str, Any]:
        return self.model_dump(
            exclude={"email_address", "authorization_code"}, exclude_unset=True
        )


class ChatContext(BaseModel):
    mail: MailSelection | None = None
    scope: str | None = Field(default=None, max_length=64)
    group: str | None = Field(default=None, max_length=80)
    task: str | None = Field(default=None, max_length=80)
    source: str | None = Field(default=None, max_length=80)
    view: (
        Literal["projects", "assistant", "screening", "organize", "outbox", "mailbox"]
        | None
    ) = None
    model_config = ConfigDict(extra="forbid")
    mode: Literal["organize"] | None = None
    organize_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    project_code: str | None = Field(
        default=None, pattern=r"^[A-Z0-9][A-Z0-9_-]{1,39}$"
    )
    outbox_id: str | None = Field(default=None, min_length=1, max_length=200)
    outbox_revision: int | None = Field(default=None, ge=1, strict=True)
    job_id: str | None = Field(default=None, min_length=1, max_length=200)


class ChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=2000)
    context: ChatContext | None = None
    conversation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class ResumeReadBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    control: Literal["resume"]
    conversation_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    revision: int = Field(ge=1)


class PlanCheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    operation: Literal[
        "start", "status", "answer", "steer", "pause", "resume", "cancel"
    ]
    text: str = Field(default="", max_length=2000)
    revision: int | None = Field(default=None, ge=1, strict=True)


class ProjectInterest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str = Field(max_length=64)
    project: str = Field(max_length=80)


class HistorySearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=140)


class SendMailBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class UpdateMailBody(SendMailBody):
    to: list[str] = Field(max_length=10)
    cc: list[str] | None = Field(default=None, max_length=10)
    bcc: list[str] | None = Field(default=None, max_length=10)
    attachments: list[dict[str, str]] | None = None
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
    index = MailboxIndex(service)
    service.mailbox = index
    chat = ScreeningChat(
        service,
        WorkspaceMailChat(service, outbox, personal),
        projects,
        organizer,
        personal,
        mailbox=index,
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

    router.include_router(mailbox_routes(index), dependencies=[Depends(session)])
    if projects:
        router.include_router(project_routes(projects), dependencies=[Depends(session)])

    def failure(exc: Exception) -> HTTPException:
        code = getattr(exc, "code", "mailbox_connection_failed")
        status = (
            409
            if code
            in {
                "screening_job_active",
                "screening_account_changed",
                "outbox_busy",
                "project_sync_active",
                "project_assignment_changed",
                "project_source_unavailable",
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
                "mail_selection_changed",
                "mail_outbox_record_not_found",
                "chat_thread_not_found",
                "organize_not_found",
                "mail_outbox_item_not_found",
            }
            else 422
            if str(code).startswith(
                (
                    "chat_action_invalid",
                    "mailbox_provider_mismatch",
                    "mailbox_servers_incomplete",
                    "imap_host_unconfigured",
                    "smtp_host_unconfigured",
                    "mail_outbox_recipient_",
                    "mail_outbox_subject_",
                    "mail_outbox_body_",
                    "mail_outbox_attachment_",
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

    def require_switch_idle() -> None:
        chat.require_idle()
        if any(record["status"] == "sending" for record in outbox.list()):
            raise ScreeningError("outbox_busy")
        if organizer.task and not organizer.task.done():
            raise ScreeningError("organize_busy")
        if projects and projects.tracker.live_key:
            raise ScreeningError("project_sync_active")

    @router.post("/connect/check", dependencies=[Depends(session)])
    async def check_mailbox(body: ConnectBody) -> dict[str, Any]:
        try:
            return await service.check_mailbox(
                body.email_address, body.authorization_code, **body.servers()
            )
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/connect", dependencies=[Depends(session)])
    async def connect(body: ConnectBody) -> dict[str, Any]:
        try:
            require_switch_idle()
            chat.conversations.current()
            return await service.connect(
                body.email_address,
                body.authorization_code,
                before_switch=require_switch_idle,
                **body.servers(),
            )
        except Exception as exc:
            raise failure(exc) from None

    def require_gateway_idle() -> None:
        if chat._lock.locked():
            raise failure(ScreeningError("chat_busy"))
        if projects:
            projects.require_idle()
            if projects.tracker.live_key:
                raise failure(ScreeningError("project_sync_active"))
        if service.active_id():
            raise failure(ScreeningError("screening_job_active"))

    router.include_router(
        gateway_routes(service, require_gateway_idle), dependencies=[Depends(session)]
    )

    @router.get("/jobs", dependencies=[Depends(session)])
    async def jobs() -> dict[str, Any]:
        return {"items": [{**j, "results": []} for j in service.store.jobs()]}

    @router.get("/chat", dependencies=[Depends(session)])
    async def conversation() -> dict[str, Any]:
        return chat.snapshot()

    @router.post("/search", dependencies=[Depends(session)])
    async def search(body: HistorySearch):
        from local_host.workspace_search import search_local
        import asyncio

        key = chat.conversations.key()
        items = await asyncio.to_thread(search_local, chat, body.query)
        if key != chat.conversations.key():
            raise failure(ScreeningError("personal_changed"))
        return {"items": items}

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
    async def converse(body: ChatBody | ResumeReadBody) -> dict[str, Any]:
        if isinstance(body, ResumeReadBody):
            try:
                return await chat.resume_read(**body.model_dump())
            except Exception as exc:
                raise failure(exc) from None
        if not body.message.strip():
            raise HTTPException(422, detail={"code": "request_invalid"})
        try:
            result = await chat.send(
                body.message.strip(),
                body.context.model_dump(exclude_none=True, exclude={"mail"})
                if body.context
                else None,
                selection_request=body.context.mail if body.context else None,
                conversation_id=body.conversation_id,
                run_id=body.run_id,
            )
            result["conversation"] = chat.snapshot()["conversation"]
            if "view" not in result:
                result["view"] = (
                    "screening" if result.get("job") else chat.snapshot()["view"]
                )
            return result
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/chat/plan/{message_id}/verify", dependencies=[Depends(session)])
    async def verify_plan(message_id: str, body: PlanCheckBody) -> dict[str, Any]:
        if not chat.personal:
            raise failure(ScreeningError("chat_action_invalid"))
        from local_host.plan_check import check_plan

        try:
            return await check_plan(chat, message_id, **body.model_dump())
        except (LookupError, PermissionError, ValueError):
            raise HTTPException(409, detail={"code": "plan_check_conflict"}) from None
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/chat/plan/{message_id}/{action}", dependencies=[Depends(session)])
    async def plan(
        message_id: str, action: Literal["apply", "dismiss"], index: int | None = None
    ) -> dict[str, Any]:
        try:
            return apply_steps(chat, message_id, action == "dismiss", index)
        except Exception as exc:
            raise failure(exc) from None

    @router.post("/chat/review/{request_id}/{action}", dependencies=[Depends(session)])
    async def review_status(
        request_id: str, action: Literal["status", "cancel"], after: int | None = None
    ) -> dict[str, Any]:
        progress = chat.progress
        task = chat.review_task
        if (
            not task
            or task.done()
            or progress.get("id") != request_id
            or progress["key"] != chat.conversations.key()
        ):
            return {"running": False}
        if action == "cancel":
            if progress.get("committing") or progress.get("draft_id"):
                return {"running": False}
            progress["cancelled"] = True
            task.cancel()
        elif watch := progress.get("live"):
            await watch.wait(after)
            if (
                task.done()
                or chat.progress is not progress
                or progress.get("cancelled")
            ):
                return {"running": False}
            try:
                watch.check()
            except ScreeningError:
                return {"running": False}
        return {
            "running": True,
            **(
                {"revision": progress["live"].revision}
                if action == "status" and progress.get("live")
                else {}
            ),
            **{k: progress.get(k) for k in ("stage", "done", "total")},
            **(
                {
                    k: progress[k]
                    for k in ("activity", "generated", "draft_preview", "committing")
                    if k in progress
                }
                if action == "status"
                else {}
            ),
            **(
                {"draft_id": progress["draft_id"]}
                if progress.get("draft_id") and action == "status"
                else {}
            ),
        }

    if personal:

        @router.post("/assistant/interest", dependencies=[Depends(session)])
        async def interest(body: ProjectInterest):
            personal.observe(body.scope, body.project, "open")
            return {"ok": True}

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
            return await present_message(
                await organizer.original(job_id, result_id), service=service
            )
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

    @router.get("/outbox/{outbox_id}/source", dependencies=[Depends(session)])
    async def source(outbox_id: str) -> dict[str, Any]:
        try:
            return await present_message(outbox.source_raw(outbox_id), service=service)
        except Exception as exc:
            raise failure(exc) from None

    @router.patch("/outbox/{outbox_id}", dependencies=[Depends(session)])
    async def update_outgoing(outbox_id: str, body: UpdateMailBody) -> dict[str, Any]:
        try:
            record = outbox.update(
                outbox_id,
                body.revision,
                body.to,
                body.subject,
                body.body_text,
                cc=body.cc,
                bcc=body.bcc,
                attachments=body.attachments,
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
