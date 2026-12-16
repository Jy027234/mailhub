"""Refresh a workspace with a live session or an explicit, revalidated offline grant."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from time import monotonic
from uuid import UUID

from browser_auth import BrowserSessions, Session
from fastapi import HTTPException
from inbox import recent_messages
from mail_sync import MailSync
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from ocr import OcrConfig
from offline import Grant, OfflineAccess, can_connect, can_read
from online_assistant import OnlineAssistant
from outbox import Outbox
from pilot_gateway import PilotGateway, _unique_object
from shared_projects import SharedProjects
from zhiziagent_core_sdk import PlatformPrincipal

INTERVAL = 300
log = logging.getLogger("mailhub.online")


class WorkspaceJobs:
    def __init__(
        self,
        reader: SqlAlchemyMailRepository,
        sync: MailSync,
        assistant: OnlineAssistant,
        gateway: PilotGateway,
        *,
        shared: SharedProjects | None = None,
        sharing_tenants: frozenset[str] = frozenset(),
        sending_tenants: frozenset[str] = frozenset(),
        ocr_tenants: frozenset[str] = frozenset(),
        ocr: OcrConfig | None = None,
    ) -> None:
        self.reader = reader
        self.sync = sync
        self.assistant = assistant
        self.gateway = gateway
        self.offline = OfflineAccess(sync.repo, gateway)
        self.shared = shared
        self.sharing_tenants = sharing_tenants
        self.sending_tenants = sending_tenants
        self.outbox = Outbox(sync) if sending_tenants else None
        self.ocr = ocr or OcrConfig()
        self.ocr_tenants = ocr_tenants
        self.limit = asyncio.Semaphore(4)

    def can_share(self, user: PlatformPrincipal) -> bool:
        return self.shared is not None and user.tenant_id in self.sharing_tenants

    def can_send(self, user: PlatformPrincipal) -> bool:
        return (
            self.outbox is not None
            and user.tenant_id in self.sending_tenants
            and can_read(user)
            and bool({"mail.execute", "mail.*", "*"}.intersection(user.permissions))
        )

    def can_ocr(self, user: PlatformPrincipal) -> bool:
        return self.ocr.enabled and user.tenant_id in self.ocr_tenants and can_read(user)

    @classmethod
    def configured(
        cls,
        path: str,
        reader: SqlAlchemyMailRepository,
        gateway: PilotGateway,
    ) -> WorkspaceJobs:
        try:
            config = json.loads(Path(path).read_text("utf-8-sig"), object_pairs_hook=_unique_object)
            if set(config) - {
                "database_url",
                "encryption_key",
                "netease_domains",
                "sharing_tenants",
                "sending_tenants",
                "ocr_tenants",
                "parsecore",
            }:
                raise ValueError
            key = base64.b64decode(config["encryption_key"], validate=True)
            domains = config.get("netease_domains", [])
            sharing = config.get("sharing_tenants", [])
            sending = config.get("sending_tenants", [])
            ocr_tenants = config.get("ocr_tenants", [])
            ocr = OcrConfig(**config.get("parsecore", {}))
            for allowed in (sharing, sending, ocr_tenants):
                if not isinstance(allowed, list) or any(
                    not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", tenant) for tenant in allowed
                ):
                    raise ValueError
            if (
                len(key) != 32
                or len(set(key)) < 8
                or not isinstance(domains, list)
                or bool(ocr_tenants) != ocr.enabled
                or any(not re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,63}", d) for d in domains)
            ):
                raise ValueError
            writer = SqlAlchemyMailRepository.from_url(
                config["database_url"],
                pool_pre_ping=True,
                hide_parameters=True,
                pool_timeout=10,
                connect_args={"timeout": 5, "command_timeout": 30},
            )
        except (ValueError, TypeError, KeyError, OSError, AttributeError):
            raise ValueError("mailhub_sync_config_invalid") from None
        return cls(
            reader,
            MailSync(writer, key, netease_domains=frozenset(d.lower() for d in domains)),
            OnlineAssistant(writer, gateway, key, reader=reader),
            gateway,
            shared=SharedProjects(writer, key) if sharing else None,
            sharing_tenants=frozenset(sharing),
            sending_tenants=frozenset(sending),
            ocr_tenants=frozenset(ocr_tenants),
            ocr=ocr,
        )

    async def ready(self) -> None:
        await self.sync.check_ready()
        await self.assistant.check_ready()
        await self.offline.check_ready()
        if self.shared is not None:
            await self.shared.check_ready()
        if self.outbox is not None:
            await self.outbox.check_ready()

    async def authorize(
        self,
        browser: BrowserSessions,
        sid: str,
        session: Session,
        *,
        connect: bool = False,
    ) -> PlatformPrincipal:
        def active() -> None:
            if browser.sessions.get(sid) is not session or session.expires <= monotonic():
                raise HTTPException(401, "user_session_invalid")

        active()
        user = await browser.identify(session)
        active()
        if (
            user.tenant_id not in browser.tenants
            or "mailhub" not in user.apps
            or not can_read(user)
        ):
            raise HTTPException(403, "mailhub_not_enabled")
        if connect and not can_connect(user):
            raise HTTPException(403, "mail_connect_required")
        return user

    async def _process(self, browser: BrowserSessions, source: tuple[str, Session] | Grant) -> None:
        async def authorize(*, connect: bool = False) -> PlatformPrincipal:
            if isinstance(source, Grant):
                if source.tenant not in browser.tenants:
                    raise HTTPException(403, "mailhub_not_enabled")
                return await self.offline.authorize(source)
            return await self.authorize(browser, *source, connect=connect)

        async def check_sync() -> None:
            await authorize(connect=True)

        async def check_assistant() -> None:
            await authorize()

        async with self.limit:
            user = await authorize()
            if can_connect(user):
                for cid, state in (await self.sync.states(user)).items():
                    if state.get("error") == "imap_auth_failed":
                        continue
                    await check_sync()
                    try:
                        await self.sync.sync(user, UUID(cid), check_sync)
                    except HTTPException as exc:
                        if exc.status_code in (401, 403):
                            raise
                        log.warning("Mailbox sync deferred (HTTP %d)", exc.status_code)
            if self.gateway.enabled(user):
                await check_assistant()
                if (await self.assistant.state(user))["tracking"]:
                    messages = await recent_messages(self.reader, user)
                    await check_assistant()
                    await self.assistant.act(user, "tick", "", messages["data"], check_assistant)

    async def cycle(self, browser: BrowserSessions) -> None:
        # A second login must not cause duplicate collection or model calls.
        current: dict[tuple[str, str], tuple[str, Session] | Grant] = {}
        for sid, session in list(browser.sessions.items()):
            if session.expires <= monotonic():
                del browser.sessions[sid]
            else:
                current[session.tenant_id, session.user_id] = (sid, session)
        try:
            for grant in await self.offline.discover(browser.tenants):
                current.setdefault((grant.tenant, grant.subject), grant)
        except HTTPException as exc:
            log.warning("Offline refresh deferred (HTTP %d)", exc.status_code)
        results = await asyncio.gather(
            *(self._process(browser, source) for source in current.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                log.warning("Workspace refresh deferred (%s)", type(result).__name__)

    async def run(self, browser: BrowserSessions) -> None:
        while True:
            await asyncio.sleep(INTERVAL)
            await self.cycle(browser)
