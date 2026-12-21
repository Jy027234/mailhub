"""Session-only administration and the authenticated host's project surface."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Response, Request, Query
from mailhub.projects import Period, ProjectSpec
from pydantic import BaseModel, ConfigDict, Field, field_validator

from local_host.auth import make_service_auth
from local_host.project_inbox import ProjectInbox
from local_host.project_handoff import ChangeID, EditReply, edit_reply, local_replies
from local_host.project_store import ProjectError
from local_host.resume_screening import TENANT, ScreeningError
from local_host.screening_mail import _load_raw, present_message


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Automation(Input):
    auto_sync: bool


class TrackingScope(Input):
    scope: str = Field(pattern=r"^[0-9a-f]{16}$")


class TrackingSetting(TrackingScope):
    enabled: bool


class Assignment(TrackingScope):
    id: str = Field(pattern=r"^[0-9]{1,19}$")
    action: Literal["existing", "new", "ignore", "undo"]
    project: str = Field(default="", pattern=r"^[a-f0-9]{12}$")
    name: str = Field(default="", max_length=90, pattern=r"^[^\r\n\x00]+$")
    token: str = Field(default="", pattern=r"^[a-f0-9]{32}$")


class CalendarImport(TrackingScope):
    text: str = Field(min_length=1, max_length=524288)
    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def checked_date(value: str | None) -> str | None:
    if value is not None and date.fromisoformat(value).isoformat() != value:
        raise ValueError("invalid_date")
    return value


class TaskEdit(TrackingScope):
    id: str = Field(pattern=r"^[0-9a-f]{12}$")
    done: bool
    due: str | None
    _valid_due = field_validator("due")(checked_date)


class EventEdit(TrackingScope):
    remind: bool | None = None
    id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    day: str
    title: str = Field(min_length=1, max_length=100, pattern=r"\S")
    clock: str = Field(default="", pattern=r"^(?:([01]\d|2[0-3]):[0-5]\d)?$")
    remove: bool = False
    _valid_day = field_validator("day")(checked_date)


class Connection(Automation):
    email_address: str = Field(max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    authorization_code: str = Field(min_length=1, max_length=512)
    imap_host: str = Field(default="", max_length=253, pattern=r"^$|^[a-zA-Z0-9.-]+$")


class Review(Input):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    approve: bool
    expected_revision: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")] | None


class Synchronize(Input):
    reset: bool = False


class Claim(Input):
    source: int = Field(gt=0, lt=2**63)


async def project_original(inbox: ProjectInbox, code: str, source: int) -> bytes:
    if code == "discovery":
        account, snapshot = inbox.tracker.current()
        ref = snapshot.get("sources", {}).get(str(source))
        if not ref or ref["folder"] not in {
            item.get("folder_ref") for item in account.get("folders", [])
        }:
            raise ProjectError("project_not_found", 404)
        try:
            return await _load_raw(inbox.workspace, account, **ref)
        except ScreeningError:
            raise ProjectError("project_source_unavailable", 503) from None
    account = inbox.account()
    if code not in inbox.specs(account) or not 0 < source < 2**63:
        raise ProjectError("project_not_found", 404)
    return inbox.store.source(account["scope"], source, code)[0]


async def dedicated_message(
    inbox: ProjectInbox, code: str, source: int, subject: str | None = None
) -> dict[str, Any]:
    scope = inbox.account()["scope"]

    def require_access() -> None:
        account = inbox.account()
        project = inbox.specs(account).get(code)
        if (
            account["scope"] != scope
            or not project
            or (subject is not None and not project.allows(subject, review=True))
            or not 0 < source < 2**63
        ):
            raise ProjectError("project_not_found", 404)

    require_access()
    raw = inbox.store.source(scope, source, code)[0]
    result = await present_message(
        raw, service=inbox.workspace, scope="project:" + scope
    )
    # Attachment parsing can outlive a reviewer grant or a mailbox connection.
    require_access()
    return result


def project_routes(inbox: ProjectInbox) -> APIRouter:
    router = APIRouter(prefix="/projects")

    @router.get("")
    async def dashboard(
        request: Request, code: str | None = None, period: Period = "week"
    ) -> dict[str, Any]:
        result = inbox.dashboard(code, period)
        if result.get("selected"):
            result["reply_drafts"] = local_replies(
                inbox, result["account"]["scope"], result["selected"]
            )
        data = {**result, **inbox.tracker.dashboard()}
        personal = getattr(request.app.state, "personal", None)
        if (
            personal
            and "discovery" in data
            and "tracking" in data
            and data["discovery"].get("events") is not None
        ):
            from local_host.calendar_reminders import annotate
            from local_host.workday import enrich

            enrich(personal, data["discovery"])
            annotate(personal, data["discovery"])
        return data

    @router.post("/discovery/automation")
    async def track(body: TrackingSetting) -> dict[str, bool]:
        await inbox.tracker.configure(body.scope, body.enabled)
        return {"enabled": body.enabled}

    @router.post("/discovery/sync", status_code=202)
    async def track_now(body: TrackingScope) -> dict[str, bool]:
        inbox.tracker.start(body.scope)
        return {"started": True}

    @router.post("/discovery/task")
    async def task(body: TaskEdit) -> dict[str, bool]:
        inbox.tracker.edit_task(body.scope, body.id, body.done, body.due)
        return {"saved": True}

    @router.post("/discovery/assignment")
    async def assignment(body: Assignment) -> dict[str, bool]:
        inbox.tracker.assign(
            body.scope,
            body.id,
            body.action,
            body.project,
            body.name.strip(),
            body.token,
        )
        return {"saved": True}

    @router.post("/discovery/event")
    async def event(body: EventEdit) -> dict[str, bool]:
        inbox.tracker.event(
            body.scope,
            body.id,
            body.day,
            body.title.strip(),
            body.clock,
            body.remove,
            body.remind,
        )
        return {"saved": True}

    @router.post("/discovery/calendar-import")
    async def calendar_import(body: CalendarImport) -> dict[str, Any]:
        from local_host.calendar_import import import_calendar

        return import_calendar(inbox.tracker, body.scope, body.text, body.revision)

    @router.post("/connect")
    async def connect(body: Connection) -> dict[str, bool]:
        await inbox.connect(
            body.email_address, body.authorization_code, body.imap_host, body.auto_sync
        )
        return {"connected": True}

    @router.post("/disconnect")
    async def disconnect() -> dict[str, bool]:
        inbox.disconnect()
        return {"connected": False}

    @router.post("/configure")
    async def configure(body: ProjectSpec) -> dict[str, str]:
        inbox.configure(body)
        return {"code": body.code}

    @router.post("/automation")
    async def automation(body: Automation) -> dict[str, bool]:
        inbox.automation(body.auto_sync)
        return {"auto_sync": body.auto_sync}

    @router.post("/sync", status_code=202)
    async def sync(body: Synchronize) -> dict[str, bool]:
        inbox.start(reset=body.reset)
        return {"started": True}

    @router.post("/stop")
    async def stop() -> dict[str, bool]:
        await inbox.stop()
        return {"running": inbox.active()}

    @router.post("/{code}/reply-drafts/{change_id}")
    async def update_reply(
        code: str, change_id: ChangeID, body: EditReply
    ) -> dict[str, bool]:
        edit_reply(inbox, code, change_id, body)
        return {"saved": True}

    @router.post("/{code}/claim", status_code=202)
    async def claim(code: str, body: Claim) -> dict[str, bool]:
        inbox.start(claim=(body.source, code))
        return {"started": True}

    @router.post("/{code}/review")
    async def review(code: str, body: Review) -> dict[str, str]:
        inbox.review(code, body.id, body.approve, body.expected_revision)
        return {"id": body.id, "status": "approved" if body.approve else "rejected"}

    @router.get("/{code}/sources/{source}")
    async def message(code: str, source: int) -> dict[str, Any]:
        if code != "discovery":
            return await dedicated_message(inbox, code, source)
        return await present_message(
            await project_original(inbox, code, source),
            service=inbox.workspace,
        )

    @router.get("/{code}/sources/{source}/raw")
    async def raw(code: str, source: int) -> Response:
        return Response(
            await project_original(inbox, code, source),
            media_type="message/rfc822",
            headers={
                "Content-Disposition": 'attachment; filename="mailhub-project.eml"'
            },
        )

    return router


def platform_projects(inbox: ProjectInbox) -> APIRouter:
    # These headers are trusted only behind the service bearer check. Never grant
    # administrator access to a caller-supplied subject, even the local owner's id.
    router = APIRouter(
        prefix="/v1/mail-host/projects",
        dependencies=[make_service_auth(inbox.workspace.settings.service_token)],
    )

    def identify(tenant: str, subject: str) -> str:
        if tenant != TENANT or not subject.strip():
            raise ProjectError("project_access_denied", 403)
        return subject

    @router.get("")
    async def projects(
        x_mailhub_tenant: str = Header(), x_mailhub_subject: str = Header()
    ) -> dict[str, Any]:
        subject = identify(x_mailhub_tenant, x_mailhub_subject)
        return {
            "data": [
                {
                    "code": p.code,
                    "name": p.name,
                    "can_review": p.allows(subject, review=True),
                }
                for p in inbox.specs(inbox.account()).values()
                if p.allows(subject)
            ]
        }

    @router.get("/{code}/report")
    async def report(
        code: str,
        period: Period = "week",
        x_mailhub_tenant: str = Header(),
        x_mailhub_subject: str = Header(),
    ) -> dict[str, Any]:
        subject = identify(x_mailhub_tenant, x_mailhub_subject)
        return {"data": inbox.report(code, period, subject)}

    @router.get("/{code}/events")
    async def events(
        code: str,
        x_mailhub_tenant: str = Header(),
        x_mailhub_subject: str = Header(),
        after: int = Query(default=0, ge=0, lt=2**63),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        """Incremental invalidations. Consumers pull the authorized report for content."""
        subject = identify(x_mailhub_tenant, x_mailhub_subject)
        account = inbox.account()
        project = inbox.specs(account).get(code)
        if not project or not project.allows(subject):
            raise ProjectError("project_not_found", 404)
        return {
            "data": inbox.store.activity(
                account["scope"],
                code,
                after,
                limit,
                project.allows(subject, review=True),
            )
        }

    # These two operations are for a human review UI on the trusted host. They
    # are deliberately not registered as Agentctl capabilities.
    @router.post("/{code}/review")
    async def review(
        code: str,
        body: Review,
        x_mailhub_tenant: str = Header(),
        x_mailhub_subject: str = Header(),
    ) -> dict[str, Any]:
        subject = identify(x_mailhub_tenant, x_mailhub_subject)
        inbox.review(code, body.id, body.approve, body.expected_revision, subject)
        return {
            "data": {
                "id": body.id,
                "status": "approved" if body.approve else "rejected",
            }
        }

    @router.get("/{code}/sources/{source}")
    async def message(
        code: str,
        source: int,
        x_mailhub_tenant: str = Header(),
        x_mailhub_subject: str = Header(),
    ) -> dict[str, Any]:
        subject = identify(x_mailhub_tenant, x_mailhub_subject)
        return {"data": await dedicated_message(inbox, code, source, subject)}

    return router
