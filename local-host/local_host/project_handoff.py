"""Dedicated mailbox handoff. Only OPS can attest acceptance. No delivery port."""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, Header, HTTPException, Request
from mailhub.projects import SENSITIVE
from pydantic import BaseModel, ConfigDict, Field

from local_host.auth import make_service_auth
from local_host.dlp import evaluate_text
from local_host.project_inbox import ProjectInbox
from local_host.project_store import ProjectError
from local_host.resume_screening import TENANT, cache_key

UUIDText = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
]
ChangeID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class Acceptance(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    task_id: UUIDText
    version_id: UUIDText
    acceptance_id: UUIDText
    evidence_id: UUIDText
    verdict: Literal["ACCEPTED"]


class EditReply(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: int = Field(gt=0)
    subject: str = Field(min_length=1, max_length=200, pattern=r"^[^\r\n\x00]+$")
    body: str = Field(min_length=1, max_length=8000, pattern=r"\S")


def _plans(inbox: ProjectInbox, db: Any, scope: str, code: str) -> dict[str, Any]:
    events = inbox.store._events(db, scope, code, check_source=True)
    latest = {e["topic"].casefold(): e for e in events if e["status"] == "approved"}
    result = {}
    for key, event in latest.items():
        if event["kind"] != "plan" or not event["verified_source"]:
            continue
        text = event["topic"] + " " + event["summary"]
        if (
            SENSITIVE.search(text)
            or evaluate_text(text).categories
            or "@" in text
            or not text.isprintable()
        ):
            continue
        result[event["id"]] = {
            "scope": scope,
            "project_code": code,
            "change_id": event["id"],
            "topic_id": cache_key(TENANT, scope, code, key),
            "title": event["topic"],
            "description": event["summary"],
        }
    return result


def handoff(
    inbox: ProjectInbox,
    tenant: str,
    scope: str,
    code: str,
    subject: str,
    change_id: str | None = None,
    acceptance: Acceptance | None = None,
) -> dict[str, Any]:
    if tenant != TENANT or not subject.strip():
        raise ProjectError("project_access_denied", 403)
    with inbox.data.connect() as db:
        # Prevent a concurrent review or account/ACL change while persisting a receipt.
        db.execute("BEGIN IMMEDIATE" if acceptance else "BEGIN")
        account = inbox.account()
        spec = inbox.specs(account).get(code)
        if (
            account["scope"] != scope
            or not spec
            or not spec.allows(subject, review=True)
        ):
            raise ProjectError("project_not_found", 404)
        plans = _plans(inbox, db, scope, code)
        if change_id is None:
            return {"data": list(plans.values())}
        if change_id not in plans:
            raise ProjectError("project_not_found", 404)
        item = plans[change_id]
        if not acceptance:
            return {"data": item}
        row = db.execute(
            "SELECT payload FROM project_reply_drafts WHERE scope=? AND project=? AND change_id=?",
            (scope, code, change_id),
        ).fetchone()
        proof = acceptance.model_dump()
        if row:
            saved = inbox.data.decode(row[0])
            if saved["proof"] != proof:
                raise ProjectError("project_revision_conflict")
            # Local edits are private and never replace the original OPS receipt.
            return {"data": saved["original"]}
        inserted = db.execute(
            "INSERT OR IGNORE INTO project_reply_evidence VALUES (?,?)",
            (cache_key("reply-evidence", acceptance.evidence_id), change_id),
        )
        if not inserted.rowcount:
            raise ProjectError("project_revision_conflict")
        original = dict(
            draft_id=uuid4().hex,
            status="pending_review",
            task_id=acceptance.task_id,
            change_id=change_id,
            subject=f"回复：{item['title']}",
            body=f"您好，\n\n关于“{item['title']}”，对应的交付物已通过项目验收。感谢您的配合。",
        )
        payload = dict(
            original=original,
            proof=proof,
            actor=subject,
            revision=1,
            created_at=datetime.now(UTC).isoformat(),
            subject=original["subject"],
            body=original["body"],
        )
        db.execute(
            "INSERT INTO project_reply_drafts VALUES (?,?,?,?)",
            (change_id, scope, code, inbox.data.encode(payload)),
        )
        return {"data": original}


def local_replies(inbox: ProjectInbox, scope: str, code: str) -> list[dict[str, Any]]:
    with inbox.data.connect() as db:
        rows = db.execute(
            "SELECT payload FROM project_reply_drafts WHERE scope=? AND project=? ORDER BY rowid DESC",
            (scope, code),
        )
        result = []
        for row in rows:
            saved = inbox.data.decode(row[0])
            result.append(
                {
                    **saved["original"],
                    **{k: saved[k] for k in ("revision", "subject", "body")},
                }
            )
        return result


def edit_reply(inbox: ProjectInbox, code: str, change_id: str, body: EditReply) -> None:
    with inbox.data.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        account = inbox.account()
        if body.scope != account["scope"] or code not in inbox.specs(account):
            raise ProjectError("project_not_found", 404)
        args = (body.scope, code, change_id)
        row = db.execute(
            "SELECT payload FROM project_reply_drafts WHERE scope=? AND project=? AND change_id=?",
            args,
        ).fetchone()
        if not row:
            raise ProjectError("project_not_found", 404)
        saved = inbox.data.decode(row[0])
        if saved["revision"] != body.revision or change_id not in _plans(
            inbox, db, body.scope, code
        ):
            raise ProjectError("project_revision_conflict")
        if not body.subject.strip():
            raise ProjectError("request_invalid", 422)
        saved.update(
            subject=body.subject,
            body=body.body,
            revision=body.revision + 1,
            edited_at=datetime.now(UTC).isoformat(),
        )
        db.execute(
            "UPDATE project_reply_drafts SET payload=? WHERE scope=? AND project=? AND change_id=?",
            (inbox.data.encode(saved), *args),
        )


def handoff_routes(inbox: ProjectInbox) -> APIRouter:
    settings = inbox.workspace.settings
    settings.validate()
    try:
        settings.validate_ops()
        verify_key = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(settings.ops_verify_key)
        )
    except ValueError:
        logging.getLogger(__name__).warning(
            "OPS handoff disabled. Check MAILHUB_OPS_TOKEN and MAILHUB_OPS_VERIFY_KEY."
        )
        return APIRouter()

    def verify(
        request: Request,
        tenant: str,
        scope: str,
        subject: str,
        acceptance: Acceptance | None = None,
    ) -> None:
        headers = request.headers
        timestamp = headers.get("x-mailhub-timestamp", "")
        signature = headers.get("x-mailhub-signature", "")
        denied = HTTPException(401, detail={"code": "ops_signature_invalid"})
        if (
            any(
                len(headers.getlist(name)) != 1
                for name in (
                    "authorization",
                    "x-mailhub-timestamp",
                    "x-mailhub-signature",
                    "x-mailhub-tenant",
                    "x-mailhub-scope",
                    "x-mailhub-subject",
                )
            )
            or not re.fullmatch("[0-9]{1,12}", timestamp)
            or abs(int(time.time()) - int(timestamp)) > 90
            or not re.fullmatch("[0-9a-f]{128}", signature)
        ):
            raise denied
        message = json.dumps(
            [
                "mailhub-ops-v1",
                timestamp,
                request.method,
                request.url.path,
                tenant,
                scope,
                subject,
                acceptance.model_dump() if acceptance else None,
            ],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            verify_key.verify(bytes.fromhex(signature), message)
        except InvalidSignature:
            raise denied from None

    router = APIRouter(
        prefix="/v1/mail-host/projects/{code}/task-items",
        dependencies=[make_service_auth(settings.ops_token)],
    )

    @router.get("")
    def items(
        request: Request,
        code: str,
        x_mailhub_tenant: str = Header(),
        x_mailhub_scope: str = Header(),
        x_mailhub_subject: str = Header(),
    ) -> dict[str, Any]:
        verify(request, x_mailhub_tenant, x_mailhub_scope, x_mailhub_subject)
        return handoff(
            inbox, x_mailhub_tenant, x_mailhub_scope, code, x_mailhub_subject
        )

    @router.get("/{change_id}")
    def item(
        request: Request,
        code: str,
        change_id: ChangeID,
        x_mailhub_tenant: str = Header(),
        x_mailhub_scope: str = Header(),
        x_mailhub_subject: str = Header(),
    ) -> dict[str, Any]:
        verify(request, x_mailhub_tenant, x_mailhub_scope, x_mailhub_subject)
        return handoff(
            inbox, x_mailhub_tenant, x_mailhub_scope, code, x_mailhub_subject, change_id
        )

    @router.post("/{change_id}/reply-draft")
    def draft(
        request: Request,
        code: str,
        change_id: ChangeID,
        body: Acceptance,
        x_mailhub_tenant: str = Header(),
        x_mailhub_scope: str = Header(),
        x_mailhub_subject: str = Header(),
    ) -> dict[str, Any]:
        verify(request, x_mailhub_tenant, x_mailhub_scope, x_mailhub_subject, body)
        return handoff(
            inbox,
            x_mailhub_tenant,
            x_mailhub_scope,
            code,
            x_mailhub_subject,
            change_id,
            body,
        )

    return router
