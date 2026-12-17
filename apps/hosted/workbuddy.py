"""Revocable, mailbox-bound WorkBuddy grants. No browser or generic proxy access."""

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from local_host.mail_index import query_terms
from local_host.mail_outbox import MailOutboxError
from local_host.resume_screening import ScreeningError
from local_host.screening_routes import COOKIE, sign_token
from local_host.screening_store import mailbox_scope, valid_mailbox

IDLE = 30 * 86400
LIFETIME = 90 * 86400
SCOPE = {
    "search": "mail.read",
    "projects": "projects.read",
    "tasks": "projects.read",
    "draft": "drafts.create",
    "request-send": "send.request",
}


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Grant(Payload):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[\p{L}\p{N}_. -]+$")
    scopes: list[str]


class Change(Payload):
    action: Literal["renew", "update", "revoke"]
    revision: int = Field(ge=1)
    scopes: list[str] | None = None


class Query(Payload):
    query: str = Field(default="", max_length=120)
    limit: int = Field(default=5, ge=1, le=10)


class Draft(Payload):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,64}$")
    to: list[str] = Field(min_length=1, max_length=100)
    subject: str = Field(min_length=1)
    body_text: str = Field(min_length=1)


def validate(scopes, can_send):
    if (
        not scopes
        or len(set(scopes)) != len(scopes)
        or set(scopes) - set(SCOPE.values())
    ):
        raise HTTPException(422, "invalid_scopes")
    if "send.request" in scopes:
        if "drafts.create" not in scopes:
            raise HTTPException(422, "draft_scope_required")
        if not can_send:
            raise HTTPException(403, "mail_execute_required")


def binding(local):
    account = local.state.resume_screening.store.config("account") or {}
    if not valid_mailbox(account) or not account.get("credential_ref"):
        return None
    key = [
        mailbox_scope(account),
        account.get("workspace_ref"),
        account["credential_ref"],
    ]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def public(row):
    keys = (
        "id",
        "name",
        "created_at",
        "last_used_at",
        "expires_at",
        "renew_until",
        "revision",
    )
    return {**{k: row[k] for k in keys}, "scopes": json.loads(row["scopes"])}


def now():
    return int(time.time())


def expired(row):
    return min(row["expires_at"], row["renew_until"]) <= now()


class Devices:
    def __init__(self, pool):
        self.path = pool.registry
        self.key = pool.secret
        with self.open() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS workbuddy(
                id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, tenant TEXT NOT NULL,
                subject TEXT NOT NULL, mailbox TEXT NOT NULL, name TEXT NOT NULL,
                scopes TEXT NOT NULL, created_at INTEGER NOT NULL, last_used_at INTEGER,
                expires_at INTEGER NOT NULL, renew_until INTEGER NOT NULL, revision INTEGER NOT NULL
            )""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS device_owner ON workbuddy(tenant,subject)"
            )

    def open(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return closing(db)

    def digest(self, token):
        return hmac.digest(self.key, token.encode(), "sha256").hex()

    def listing(self, owner, available, can_send):
        with self.open() as db:
            rows = db.execute(
                "SELECT * FROM workbuddy WHERE tenant=? AND subject=? ORDER BY created_at DESC",
                owner,
            )
            return dict(
                devices=[public(r) for r in rows],
                available=available,
                can_send=can_send,
            )

    def create(self, owner, mailbox, form):
        if not mailbox:
            raise HTTPException(409, "mailbox_not_connected")
        token = "mhwb_" + secrets.token_urlsafe(32)
        stamp = now()
        with self.open() as db:
            row = db.execute(
                """INSERT INTO workbuddy VALUES(?,?,?,?,?,?,?,?,NULL,?,?,1) RETURNING *""",
                (
                    secrets.token_hex(16),
                    self.digest(token),
                    *owner,
                    mailbox,
                    form.name,
                    json.dumps(form.scopes),
                    stamp,
                    stamp + IDLE,
                    stamp + LIFETIME,
                ),
            ).fetchone()
            return dict(token=token, device=public(row))

    def change(self, owner, device_id, form, can_send, mailbox):
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM workbuddy WHERE tenant=? AND subject=? AND id=?",
                (*owner, device_id),
            ).fetchone()
            if not row or row["revision"] != form.revision:
                raise HTTPException(409, "device_changed")
            if (form.action == "update") != ("scopes" in form.model_fields_set):
                raise HTTPException(422, "invalid_change")
            if form.action == "revoke":
                db.execute("DELETE FROM workbuddy WHERE id=?", (device_id,))
            else:
                if expired(row) or row["mailbox"] != mailbox:
                    raise HTTPException(409, "reauthorize_device")
                if form.action == "update":
                    validate(form.scopes, can_send)
                    db.execute(
                        "UPDATE workbuddy SET scopes=?,revision=revision+1 WHERE id=?",
                        (json.dumps(form.scopes), device_id),
                    )
                else:
                    validate(json.loads(row["scopes"]), can_send)
                    stamp = now()
                    db.execute(
                        """UPDATE workbuddy SET expires_at=?,renew_until=?,revision=revision+1
                        WHERE id=?""",
                        (stamp + IDLE, stamp + LIFETIME, device_id),
                    )
            db.commit()

    def lookup(self, digest):
        with self.open() as db:
            row = db.execute(
                "SELECT * FROM workbuddy WHERE digest=?", (digest,)
            ).fetchone()
        if not row or expired(row):
            raise HTTPException(401, "device_inactive")
        return row

    def disconnect(self, digest):
        with self.open() as db:
            db.execute("DELETE FROM workbuddy WHERE digest=?", (digest,))

    def check(self, row, local):
        current = self.lookup(row["digest"])
        if current["mailbox"] != binding(local):
            self.disconnect(row["digest"])
            raise HTTPException(401, "device_inactive")
        if current["revision"] != row["revision"]:
            raise HTTPException(409, "device_changed")

    def touch(self, row):
        stamp = now()
        with self.open() as db:
            current = db.execute(
                """UPDATE workbuddy SET last_used_at=?,expires_at=min(renew_until,?)
                WHERE id=? AND revision=? AND expires_at>? AND renew_until>? RETURNING *""",
                (stamp, stamp + IDLE, row["id"], row["revision"], stamp, stamp),
            ).fetchone()
            if not current:
                raise HTTPException(409, "device_changed")
            return public(current)


def text(value, size=160):
    return " ".join(value.split())[:size] if isinstance(value, str) else ""


async def read(local, action, query):
    # Fixed routes and projections only. Never dispatch a caller-provided path.
    secret = local.state.resume_screening.settings.service_token
    cookie = sign_token(secret, "session", now() + 60)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local, client=("127.0.0.1", 0)),
        base_url="http://127.0.0.1",
        trust_env=False,
        headers={"origin": "http://127.0.0.1", "cookie": f"{COOKIE}={cookie}"},
    ) as client:
        if action == "search":
            result = await client.post(
                "/api/workspace/mailbox/list",
                json={"query": query.query, "refresh": False},
            )
        else:
            result = await client.get("/api/workspace/projects")
    if result.status_code != 200:
        raise HTTPException(503, "workspace_unavailable")
    data = result.json()
    if action != "search":
        return project_results(data, query.query, query.limit, action == "tasks")
    index = data.get("index") or {}
    return dict(
        loading=bool(data.get("loading")),
        refresh_failed=bool(data.get("failed")),
        matched=data["matched"],
        visible=data["total"],
        indexed=index.get("indexed"),
        partial_attachments=index.get("partial"),
        items=[
            dict(subject=text(r.get("subject")), date=text(r.get("date"), 40))
            for r in data["items"][: query.limit]
        ],
    )


def project_results(data, query, limit, tasks):
    tracking = data.get("tracking") or {}
    rows = []
    terms = query_terms(query)
    for group in (data.get("discovery") or {}).get("groups", []):
        name = text(group.get("name"))
        if not all(term in name.casefold() for term in terms):
            continue
        pending = [t for t in group.get("tasks") or [] if not t.get("done")]
        if tasks:
            for item in pending:
                rows.append(
                    dict(
                        project=name,
                        task=text(item.get("text"), 220),
                        due=text(item.get("due"), 24),
                        estimated=bool(item.get("estimated")),
                    )
                )
        else:
            rows.append(
                dict(
                    project=name,
                    status=text(group.get("status")),
                    progress=text(group.get("summary"), 240),
                    open_tasks=len(pending),
                )
            )
    if tasks:
        rows.sort(key=lambda r: (not r["due"], r["due"]))
    return dict(
        tracking=bool(tracking.get("enabled")),
        last_sync=text(tracking.get("last_sync"), 40),
        sync_error=bool(tracking.get("error")),
        matched=len(rows),
        items=rows[:limit],
    )


async def parse(request, model):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 256 * 1024:
            raise HTTPException(413, "payload_too_large")
        data.extend(chunk)
    try:
        return model.model_validate_json(data)
    except ValidationError:
        raise HTTPException(422, "invalid_request") from None


def workbuddy_router(pool, principal):
    router = APIRouter(prefix="/api/workspace/workbuddy")
    devices = Devices(pool)

    async def authorize(owner):
        if not await pool.delegated(owner, require_response=True):
            raise HTTPException(403, "workbuddy_unavailable")

    async def recheck(request, owner):
        current, can_send = await principal(request, with_permissions=True)
        if current != owner:
            raise HTTPException(409, "session_changed")
        return can_send

    @router.get("/devices")
    async def listing(request: Request):
        owner = await principal(request)
        available = await pool.delegated(owner)
        return devices.listing(owner, available, await recheck(request, owner))

    @router.post("/devices")
    async def grant(request: Request):
        owner = await principal(request)
        form = await parse(request, Grant)
        await authorize(owner)
        async with pool.lease(owner) as local:
            validate(form.scopes, await recheck(request, owner))
            return devices.create(owner, binding(local), form)

    @router.post("/devices/{device_id}")
    async def change(request: Request, device_id: str):
        owner = await principal(request)
        form = await parse(request, Change)
        if form.action == "revoke":
            can_send = await recheck(request, owner)
            devices.change(owner, device_id, form, can_send, None)
            available = await pool.delegated(owner)
            can_send = await recheck(request, owner)
        else:
            await authorize(owner)
            available = True
            async with pool.lease(owner) as local:
                can_send = await recheck(request, owner)
                devices.change(owner, device_id, form, can_send, binding(local))
        return devices.listing(owner, available, can_send)

    @router.post("/device/{action}")
    async def invoke(request: Request, action: str):
        headers = request.headers
        if (
            headers.getlist("x-mailhub-client") != ["workbuddy"]
            or any(key in headers for key in ("origin", "cookie", "x-mailhub-session"))
            or len(headers.getlist("authorization")) != 1
            or not re.fullmatch(
                r"Bearer mhwb_[a-zA-Z0-9_-]{43}", headers["authorization"]
            )
        ):
            raise HTTPException(401, "invalid_device")
        if action not in SCOPE and action not in ("disconnect", "status"):
            raise HTTPException(404, "not_found")
        write = action in ("draft", "request-send")
        form = await parse(
            request, Draft if write else Query if action in SCOPE else Payload
        )
        digest = devices.digest(headers["authorization"][7:])
        row = devices.lookup(digest)
        if action == "disconnect":
            devices.disconnect(digest)
            return {"connected": False}
        if action in SCOPE and SCOPE[action] not in json.loads(row["scopes"]):
            raise HTTPException(403, "device_scope_required")
        owner = row["tenant"], row["subject"]
        await authorize(owner)
        async with pool.lease(owner) as local:
            devices.check(row, local)
            if action == "status":
                return {"device": devices.touch(row)}
            if write:
                # Only a draft may be created. SMTP still needs a browser principal
                # and mail.execute at the original delivery boundary.
                try:
                    record = await local.state.mail_outbox.device_draft(
                        device_id=row["id"],
                        request_send=action == "request-send",
                        **form.model_dump(),
                    )
                except ScreeningError:
                    raise HTTPException(409, "request_conflict") from None
                except MailOutboxError:
                    raise HTTPException(422, "invalid_draft") from None
                result = dict(
                    draft_id=record["id"],
                    status=record["status"],
                    requires_confirmation=True,
                )
            else:
                result = await read(local, action, form)
                # A mailbox read may have waited on network I/O. Fence the response
                # against concurrent revocation, scope changes and account switches.
                await authorize(owner)
                devices.check(row, local)
            devices.touch(row)
            return result

    return router
