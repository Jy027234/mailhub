"""Short-lived, selection-bound manual mailbox actions for the signed-in local owner."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from local_host.mail_index import Record, mail_key
from local_host.project_tracking import folders as tracking_folders
from local_host.resume_screening import SUBJECT, TENANT, cache_key
from local_host.screening_mail import _load_raw
from mailhub.connectors.imap_management import (
    Selection,
    apply_selection,
    inspect_selection,
)

if TYPE_CHECKING:
    from local_host.mailbox_view import MailboxIndex


class Enable(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[Annotated[str, Field(pattern="^[a-f0-9]{64}$")]] = Field(
        min_length=1, max_length=500
    )
    consent: StrictBool


class Access(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant: str = Field(pattern="^[a-f0-9]{64}$")


class Action(Access):
    action: Literal["read", "unread", "star", "unstar", "move"]
    destination: str = Field(default="", max_length=1000)
    confirmation: str = Field(default="", max_length=128)


@dataclass
class Grant:
    token: str
    session: str
    expires: float
    account: Record
    ids: list[str]
    selection: Selection
    destinations: dict[str, str]
    confirmation: str = ""
    confirmed_destination: str = ""


def _session(request: Request) -> str:
    # The parent workspace router already checks loopback, origin and signature.
    cookie = request.cookies.get("mailhub_workspace")
    if not cookie:
        raise HTTPException(401, detail={"code": "workspace_session_expired"})
    return cache_key(cookie)


def _reject(code: str) -> HTTPException:
    return HTTPException(409, detail={"code": code})


def _selection(index: MailboxIndex, account: Record, ids: list[str]) -> Selection:
    index._check(account)
    if index.failed or (index.task and not index.task.done()):
        raise _reject("mailbox_refreshing")
    if len(set(ids)) != len(ids) or any(
        key not in index.sources or mail_key(account, index.sources[key]) != key
        for key in ids
    ):
        raise _reject("mail_selection_changed")
    sources = [index.sources[key] for key in ids]
    folder, validity, _ = sources[0]
    if any(source[:2] != (folder, validity) for source in sources):
        raise _reject("mailbox_single_folder")
    if not any(
        f["ref"] == folder
        and f.get("validity") == validity
        and f["status"] in {"ready", "partial"}
        for f in index.folders
    ):
        raise _reject("mail_selection_changed")
    return Selection(folder, validity, [s[2] for s in sources])


def _targets(index: MailboxIndex, selected: Selection) -> tuple[dict[str, str], str]:
    protected = set(tracking_folders(index.account))
    protected.update(
        tracking_folders(
            {
                "folders": [
                    {"folder_ref": f["ref"], "name": f["name"]} for f in index.folders
                ]
            }
        )
    )
    for f in index.folders:
        if {a.lower() for a in f.get("attributes", [])} & {
            r"\sent",
            r"\trash",
            r"\junk",
            r"\drafts",
            r"\all",
        } or f["name"].casefold() in {
            "收件箱",
            "草稿箱",
            "垃圾邮件",
            "垃圾箱",
            "已删除",
            "废纸篓",
            "trash",
            "spam",
            "junk",
            "deleted items",
            "drafts",
        }:
            protected.add(f["ref"])
    if selected.folder in protected:
        return {}, "protected"
    if len(selected.uids) != 1:
        return {}, "single"
    targets = {
        f["ref"]: f["validity"]
        for f in index.folders
        if f["ref"] not in protected
        and f["ref"] != selected.folder
        and f["status"] == "ready"
        and f.get("validity")
    }
    return targets, "" if targets else "none"


def management_routes(index: MailboxIndex) -> APIRouter:
    router = APIRouter(prefix="/management")
    service = index.service
    stores = service.credentials
    active: Grant | None = None

    def audit(grant: Grant, action: str, state: str, destination: str = "") -> None:
        stores.record_audit(
            event={
                "event_type": "workspace.mailbox." + action,
                "status": state,
                "tenant_id": TENANT,
                "subject_id": SUBJECT,
                "selection_digest": cache_key(grant.ids),
                "count": len(grant.ids),
                "operation_digest": cache_key(grant.token, action, destination),
            }
        )

    @router.post("/enable")
    async def enable(body: Enable, request: Request) -> Record:
        nonlocal active
        session = _session(request)
        if service.settings.require_four_eyes or not body.consent:
            raise _reject("mailbox_management_denied")
        account = index.account
        selected = _selection(index, account, body.ids)
        try:
            flags, can_move = await asyncio.to_thread(
                inspect_selection,
                account["imap_host"],
                account["imap_port"],
                service.credential(account),
                selected,
            )
        except Exception:
            raise _reject("mailbox_inspection_failed") from None
        _selection(index, account, body.ids)
        targets, reason = _targets(index, selected)
        if not can_move:
            targets, reason = {}, reason or "unsupported"
        grant = Grant(
            secrets.token_hex(32),
            session,
            time.monotonic() + 300,
            account,
            body.ids,
            selected,
            targets,
        )
        audit(grant, "management", "enabled")
        active = grant
        return dict(
            grant=grant.token,
            folder=selected.folder,
            subject=next(
                (r["subject"] for r in index.rows if r["id"] == body.ids[0]), ""
            )
            if len(body.ids) == 1
            else "",
            targets=list(targets),
            blocked=reason,
            flags={k: flags[index.sources[k][2]] for k in body.ids},
        )

    def access(request: Request, body: Access) -> Grant:
        if (
            not active
            or active.session != _session(request)
            or not secrets.compare_digest(active.token, body.grant)
            or time.monotonic() >= active.expires
        ):
            raise _reject("mailbox_grant_expired")
        return active

    @router.post("/disable")
    async def disable(body: Access, request: Request) -> Record:
        nonlocal active
        grant = access(request, body)
        active = None
        audit(grant, "management", "disabled")
        return {"disabled": True}

    @router.post("/action")
    async def act(body: Action, request: Request) -> Record:
        nonlocal active
        grant = access(request, body)
        account = grant.account
        selected = _selection(index, account, grant.ids)
        if selected != grant.selection or service.settings.require_four_eyes:
            raise _reject("mailbox_management_denied")
        destination = None
        if body.action == "move":
            ref = body.destination
            validity = grant.destinations.get(ref)
            if not validity or _targets(index, selected)[0].get(ref) != validity:
                raise _reject("mailbox_move_denied")
            destination = (ref, validity)
        elif body.destination or body.confirmation:
            raise _reject("mailbox_management_denied")

        action_id = "workspace.mailbox." + body.action
        digest = cache_key(grant.token, grant.session, grant.ids, destination)
        if destination and body.confirmation:
            if (
                grant.confirmation != body.confirmation
                or grant.confirmed_destination != body.destination
            ):
                raise _reject("mailbox_confirmation_invalid")
            confirmation = body.confirmation
        else:
            confirmation = stores.create_approval(
                tenant_id=TENANT,
                subject_id=SUBJECT,
                action_id=action_id,
                action_digest=digest,
            )
            if destination:
                grant.confirmation = confirmation
                grant.confirmed_destination = body.destination
                audit(grant, body.action, "pending", body.destination)
                return {"confirmation": confirmation}

        # Consume the browser grant before the first await, including on failure.
        active = None
        issued = False

        def authorize() -> None:
            nonlocal issued
            if (
                time.monotonic() >= grant.expires
                or account != service.store.config("account")
                or not stores.verify_approval(
                    confirmation_ref=confirmation,
                    approver_subject_id=SUBJECT,
                    action_id=action_id,
                    action_digest=digest,
                )
            ):
                raise _reject("mailbox_confirmation_invalid")
            audit(grant, body.action, "executing", body.destination)
            issued = True

        async def execute() -> Record:
            # Account replacement takes the same lock. A client disconnect cannot
            # release it while the worker is still about to write.
            async with service.start_lock:
                try:
                    index._check(account)
                    if destination:
                        # Preserve the exact original under its former source key.
                        await _load_raw(
                            service,
                            account,
                            selected.folder,
                            selected.validity,
                            selected.uids[0],
                        )
                    verified = await asyncio.to_thread(
                        apply_selection,
                        account["imap_host"],
                        account["imap_port"],
                        service.credential(account),
                        selected,
                        body.action,
                        destination,
                        authorize,
                    )
                except Exception:
                    if not issued:
                        audit(grant, body.action, "blocked", body.destination)
                        raise _reject("mailbox_action_blocked") from None
                    verified = False
                state = "applied" if verified else "unknown"
                audit(grant, body.action, state, body.destination)
                if destination:
                    index.ensure(refresh=True)
                return {"status": state}

        return await asyncio.shield(execute())

    return router
