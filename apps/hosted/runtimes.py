"""One original MailHub application lifecycle per authorized organization/member."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException
from zhiziagent_core_sdk import CoreSDKError, TokenContext
from model_delegation import OPERATION, WorkspaceModel, validate_model
from local_host.app import create_host_app
from local_host.broker import build_broker
from local_host.config import HostSettings, integration_settings
from local_host.stores import LocalStores

log = logging.getLogger("mailhub.hosted")
Owner = tuple[str, str]
browser_request = ContextVar("browser_request", default=None)


def permits(user, permission):
    return bool({"*", "mail.*", permission}.intersection(user.permissions))


def owner_of(user, tenants) -> Owner:
    if user.tenant_id not in tenants or "mailhub" not in user.apps:
        raise HTTPException(403, "mailhub_not_enabled")
    if not permits(user, "mail.read") or not permits(user, "mail.connect"):
        raise HTTPException(403, "mail_connect_required")
    return user.tenant_id, user.user_id


@dataclass
class Runtime:
    app: object
    context: object
    active: int = 0


class Workspaces:
    def __init__(self, browser, folder: Path, secret: bytes, model: dict, connections: dict):
        if len(secret) < 32:
            raise ValueError("insufficient storage key")
        validate_model(model, connections)
        self.browser = browser
        self.folder = folder
        self.secret = secret
        self.model = model
        self.connections = connections
        self.integrations: dict[Owner, dict[str, str]] = {}
        self.running: dict[Owner, Runtime] = {}
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.registry = folder / "consent.db"
        with closing(sqlite3.connect(self.registry)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS consent(
                tenant TEXT NOT NULL, subject TEXT NOT NULL, granted_at INTEGER NOT NULL,
                PRIMARY KEY(tenant, subject))""")

    def grants(self):
        with closing(sqlite3.connect(self.registry)) as db:
            return set(db.execute("SELECT tenant,subject FROM consent"))

    def consent(self, owner, enabled):
        with closing(sqlite3.connect(self.registry)) as db, db:
            if enabled:
                db.execute(
                    "INSERT OR REPLACE INTO consent VALUES(?,?,?)", (*owner, int(time.time()))
                )
            else:
                db.execute("DELETE FROM consent WHERE tenant=? AND subject=?", owner)
        self.wake.set()

    async def delegated(self, owner, *, require_response=False):
        tenant, subject = owner
        if tenant not in self.browser.tenants or tenant not in self.connections:
            return False
        entry = self.connections[tenant]
        cid = quote(entry["connection_id"], safe="")
        try:
            result = await self.browser.core.request_json(
                "POST",
                f"/integration-connections/{cid}/mailhub-access",
                headers={"Authorization": "Bearer " + entry["service_token"]},
                json={"subject_user_id": subject, "subject_tenant_id": tenant},
            )
        except CoreSDKError as exc:
            if require_response and exc.status_code != 403:
                raise HTTPException(503, "platform_core_unavailable") from None
            return False
        return result == {
            "user_id": subject,
            "tenant_id": tenant,
            "product_id": "mailhub",
            "permissions": ["mail.read", "mail.connect"],
        }

    def derive(self, owner, purpose):
        material = json.dumps([purpose, *owner], separators=(",", ":")).encode()
        return hmac.new(self.secret, material, hashlib.sha256).hexdigest()

    def settings(self, owner):
        folder = self.folder / self.derive(owner, "storage")
        folder.mkdir(mode=0o700, exist_ok=True)
        model = self.model if self.model.get("tenant_id") == owner[0] else {}
        delegate = None
        if self.model.get("mode") == "agentctl":
            model = self.model
            tenant, subject = owner
            entry = self.connections[tenant]

            async def authorized():
                if await self.online(owner):
                    return True
                return owner in self.grants() and await self.delegated(owner)

            delegate = WorkspaceModel(
                core_url=self.browser.core.base_url,
                agent_url=model["base_url"],
                model=model["model"],
                context=TokenContext(
                    connection_id=entry["connection_id"],
                    tenant_id=tenant,
                    product_id="mailhub",
                    service_token=entry["service_token"],
                    subject_user_id=subject,
                    subject_tenant_id=tenant,
                    scopes=(OPERATION,),
                    product_operation=OPERATION,
                ),
                authorized=authorized,
            )
        settings = HostSettings(
            service_token=self.derive(owner, "internal"),
            encryption_secret=self.derive(owner, "encryption"),
            database_path=folder / "workspace.db",
            mailhub_api_url="http://127.0.0.1:8000",
            gmail_enabled=False,
            gmail_client_id="",
            gmail_client_secret="",
            gmail_redirect_uri="http://127.0.0.1:8090/oauth/gmail/callback",
            gmail_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
            ai_gateway_url=model.get("base_url"),
            ai_gateway_model=model.get("model", ""),
            ai_gateway_api_key=model.get("api_key", ""),
            model_delegate=delegate,
        )
        settings.validate()
        return settings

    async def start(self, owner):
        if owner not in self.running:
            settings = self.settings(owner)
            stores = LocalStores(settings.database_path, settings.encryption_secret)
            app = create_host_app(settings, stores, build_broker(settings, settings.database_path))

            async def delivery():
                request = browser_request.get()
                if request is None:
                    raise HTTPException(403, "mail_execute_required")
                user = await self.browser.identify(self.browser.current(request))
                if owner_of(user, self.browser.tenants) != owner or not permits(
                    user, "mail.execute"
                ):
                    raise HTTPException(403, "mail_execute_required")

            app.state.mail_outbox.authorize_delivery = delivery
            context = app.router.lifespan_context(app)
            binding = integration_settings.set(self.integrations.get(owner, {}))
            try:
                await context.__aenter__()
            finally:
                integration_settings.reset(binding)
            self.running[owner] = Runtime(app, context)
        return self.running[owner]

    @asynccontextmanager
    async def lease(self, owner):
        async with self.lock:
            runtime = await self.start(owner)
            runtime.active += 1
        binding = integration_settings.set(self.integrations.get(owner, {}))
        try:
            yield runtime.app
        finally:
            integration_settings.reset(binding)
            runtime.active -= 1
            if not self.has_session(owner):
                self.wake.set()

    def has_session(self, owner):
        return any(
            (s.tenant_id, s.user_id) == owner and s.expires > time.monotonic()
            for s in self.browser.sessions.values()
        )

    async def online(self, owner):
        for sid, session in list(self.browser.sessions.items()):
            if (session.tenant_id, session.user_id) != owner:
                continue
            if session.expires <= time.monotonic():
                self.browser.sessions.pop(sid, None)
                continue
            try:
                user = await self.browser.identify(session)
                if (
                    owner_of(user, self.browser.tenants) == owner
                    and self.browser.sessions.get(sid) is session
                ):
                    return True
            except (HTTPException, CoreSDKError):
                continue
        return False

    async def cycle(self, stopping: asyncio.Event | None = None):
        granted = self.grants()
        for owner in granted.union(self.running):
            if stopping is not None and stopping.is_set():
                return
            online = await self.online(owner)
            allowed = owner in granted and not online and await self.delegated(owner)
            async with self.lock:
                if stopping is not None and stopping.is_set():
                    return
                if (online and self.has_session(owner)) or (allowed and owner in self.grants()):
                    await self.start(owner)
                elif owner in self.running and not self.running[owner].active:
                    await self.running.pop(owner).context.__aexit__(None, None, None)

    async def run(self, stopping: asyncio.Event | None = None):
        stopping = stopping or asyncio.Event()
        while not stopping.is_set():
            self.wake.clear()
            try:
                await self.cycle(stopping)
            except Exception as exc:
                log.warning("Workspace cycle failed (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=15)
            except TimeoutError:
                pass

    async def close(self):
        for runtime in self.running.values():
            await runtime.context.__aexit__(None, None, None)
        self.running.clear()
