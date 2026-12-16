"""Seven-day user consent and uncached Core checks for background work."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID, uuid4

from asyncpg import PostgresError
from fastapi import HTTPException
from mail_sync import Recheck
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from pilot_gateway import PilotGateway
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection
from zhiziagent_core_sdk import CoreSDKError, PlatformPrincipal

_PERMISSIONS = ("mail.read", "mail.connect")
_OWNER = "tenant_id = :tenant AND subject_id = :subject"
_READY = text("""
    SELECT current_user = 'mailhub_sync' AND NOT r.rolsuper AND NOT r.rolbypassrls
       AND row_security_active(t.oid) AND t.relforcerowsecurity AND t.relowner <> r.oid
       AND has_table_privilege(t.oid, 'SELECT') AND has_table_privilege(t.oid, 'DELETE')
       AND has_table_privilege(t.oid, 'INSERT')
       AND has_column_privilege(t.oid, 'grant_id', 'UPDATE')
       AND has_column_privilege(t.oid, 'granted_at', 'UPDATE')
       AND has_column_privilege(t.oid, 'expires_at', 'UPDATE')
      FROM pg_class t JOIN pg_roles r ON r.rolname = current_user
     WHERE t.oid = 'mail_offline_grants'::regclass
""")


def can_read(user: PlatformPrincipal) -> bool:
    return bool({"mail.read", "mail.*", "*"}.intersection(user.permissions))


def can_connect(user: PlatformPrincipal) -> bool:
    return bool({"mail.connect", "mail.*", "*"}.intersection(user.permissions))


@dataclass(frozen=True, slots=True)
class Grant:
    tenant: str
    subject: str
    grant_id: UUID
    expires_at: datetime


class OfflineAccess:
    def __init__(self, repo: SqlAlchemyMailRepository, gateway: PilotGateway):
        self.repo = repo
        self.gateway = gateway

    @asynccontextmanager
    async def _transaction(
        self, tenant: str | None = None, subject: str | None = None
    ) -> AsyncIterator[AsyncConnection]:
        context = (
            self.repo._begin(tenant_id=tenant, subject_id=subject)
            if tenant is not None
            else self.repo.engine.begin()
        )
        try:
            async with context as conn:
                if not await conn.scalar(_READY):
                    raise HTTPException(503, "mailhub_database_not_ready")
                yield conn
        except (SQLAlchemyError, PostgresError, OSError, TimeoutError):
            raise HTTPException(503, "mailhub_database_not_ready") from None

    async def check_ready(self) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                text("SELECT tenant_id, subject_id FROM mail_offline_grants LIMIT 0")
            )

    async def discover(self, tenants: frozenset[str]) -> list[Grant]:
        active: list[Grant] = []
        for tenant in tenants.intersection(self.gateway.identities()):
            async with self._transaction(tenant) as conn:
                await conn.execute(text("SELECT set_config('mailhub.offline_scan', 'on', true)"))
                rows = await conn.execute(
                    text(
                        "SELECT subject_id, grant_id, expires_at FROM mail_offline_grants "
                        "WHERE tenant_id = :tenant AND expires_at > statement_timestamp()"
                    ),
                    {"tenant": tenant},
                )
                active.extend(Grant(tenant, *row) for row in rows)
        return active

    async def _current(self, tenant: str, subject: str) -> Grant | None:
        async with self._transaction(tenant, subject) as conn:
            result = await conn.execute(
                text(
                    f"SELECT grant_id, expires_at FROM mail_offline_grants WHERE {_OWNER} "
                    "AND expires_at > statement_timestamp()"
                ),
                {"tenant": tenant, "subject": subject},
            )
            row = result.one_or_none()
            return Grant(tenant, subject, *row) if row else None

    async def _verify(self, tenant: str, subject: str) -> PlatformPrincipal:
        identity = self.gateway.identities().get(tenant)
        if not identity or identity.connection.product_id != "mailhub":
            raise HTTPException(503, "offline_unavailable")
        connection = identity.connection
        cid = quote(connection.connection_id, safe="")
        try:
            result = await identity.core.request_json(
                "POST",
                f"/integration-connections/{cid}/mailhub-access",
                headers={"Authorization": f"Bearer {connection.service_token}"},
                json={"subject_user_id": subject, "subject_tenant_id": tenant},
            )
        except CoreSDKError:
            raise HTTPException(503, "offline_unavailable") from None
        if result != {
            "user_id": subject,
            "tenant_id": tenant,
            "product_id": "mailhub",
            "permissions": list(_PERMISSIONS),
        }:
            raise HTTPException(503, "offline_unavailable")
        # No browser credential, administrator role or wildcard permission is retained.
        return PlatformPrincipal(subject, tenant, "delegated", _PERMISSIONS, ("mailhub",))

    async def authorize(self, grant: Grant) -> PlatformPrincipal:
        user = await self._verify(grant.tenant, grant.subject)
        # Check again after the network round trip. Re-enabling creates a new
        # grant and cannot revive a job that was cancelled during an IMAP read.
        if await self._current(grant.tenant, grant.subject) != grant:
            raise HTTPException(403, "offline_grant_inactive")
        return user

    async def status(self, user: PlatformPrincipal) -> dict[str, Any]:
        available = "mailhub" in user.apps and can_read(user) and can_connect(user)
        if available:
            try:
                await self._verify(user.tenant_id, user.user_id)
            except HTTPException:
                available = False
        grant = await self._current(user.tenant_id, user.user_id)
        return {
            "available": available,
            "enabled": grant is not None,
            "expires_at": grant.expires_at.isoformat() if grant else None,
        }

    async def set_enabled(
        self, user: PlatformPrincipal, enabled: bool, recheck: Recheck
    ) -> dict[str, Any]:
        tenant, subject = user.tenant_id, user.user_id
        scope = {"tenant": tenant, "subject": subject}
        if enabled:
            if "mailhub" not in user.apps or not can_read(user) or not can_connect(user):
                raise HTTPException(403, "mail_connect_required")
            await self._verify(tenant, subject)
        await recheck()
        async with self._transaction(tenant, subject) as conn:
            if enabled:
                expires = await conn.scalar(
                    text("""
                        INSERT INTO mail_offline_grants
                          (tenant_id, subject_id, grant_id, expires_at)
                        VALUES (:tenant, :subject, :id,
                                statement_timestamp() + interval '168 hours')
                        ON CONFLICT (tenant_id, subject_id) DO UPDATE
                           SET grant_id = excluded.grant_id, granted_at = excluded.granted_at,
                               expires_at = excluded.expires_at
                        RETURNING expires_at
                    """),
                    {**scope, "id": uuid4()},
                )
                return {
                    "available": True,
                    "enabled": True,
                    "expires_at": expires.isoformat(),
                }
            await conn.execute(text(f"DELETE FROM mail_offline_grants WHERE {_OWNER}"), scope)
        return await self.status(user)
