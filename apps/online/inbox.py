"""Read-only message summaries for the online pilot."""

from typing import Any
from uuid import UUID

from fastapi import HTTPException
from mailhub.domain import ConnectionStatus
from mailhub.persistence.sqlalchemy import (
    SqlAlchemyMailRepository,
    connections,
    messages,
)
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection
from zhiziagent_core_sdk import PlatformPrincipal


async def check_message_access(conn: AsyncConnection) -> None:
    safe = await conn.scalar(
        text(
            "SELECT row_security_active('mail_messages'::regclass) "
            "AND NOT has_table_privilege('mail_messages', 'DELETE,TRUNCATE') "
            "AND NOT has_any_column_privilege('mail_messages', 'INSERT,UPDATE')"
        )
    )
    if not safe:
        raise HTTPException(503, detail="mailhub_database_not_ready")


async def recent_messages(
    repo: SqlAlchemyMailRepository,
    user: PlatformPrincipal,
    *,
    page: int | None = None,
    q: str = "",
    connection_id: UUID | None = None,
    message_ids: list[UUID] | None = None,
    locate: UUID | None = None,
) -> dict[str, Any]:
    m, c = messages.c, connections.c
    query = (
        select(
            m.message_id,
            m.connection_id,
            m.subject,
            m.sender_address,
            m.received_at,
            m.is_read,
            m.attachment_count,
            m.recipient_addresses,
            c.credential_ref.startswith("online-imap://").label("header_only"),
        )
        .join(connections, c.connection_id == m.connection_id)
        .where(
            m.tenant_id == user.tenant_id,
            c.tenant_id == user.tenant_id,
            c.subject_id == user.user_id,
            c.status == ConnectionStatus.ACTIVE.value,
        )
    )
    if connection_id:
        query = query.where(m.connection_id == connection_id)
    if message_ids is not None:
        query = query.where(m.message_id.in_(message_ids))
    if term := q.strip():
        if "\x00" in term:
            raise HTTPException(422, "invalid_request")
        query = query.where(
            or_(
                m.subject.icontains(term, autoescape=True),
                m.sender_address.icontains(term, autoescape=True),
            )
        )
    order = (m.received_at.desc(), m.message_id.desc())
    async with repo._connect(tenant_id=user.tenant_id, subject_id=user.user_id) as conn:
        await check_message_access(conn)
        meta: dict[str, int] = {}
        if page is not None:
            if locate:
                ranked = query.add_columns(
                    func.row_number().over(order_by=order).label("pos")
                ).subquery()
                pos = await conn.scalar(select(ranked.c.pos).where(ranked.c.message_id == locate))
                if pos is None:
                    raise HTTPException(404, "message_not_found")
                page = (pos - 1) // 50 + 1
            total = await conn.scalar(select(func.count()).select_from(query.subquery())) or 0
            page = min(page, max(1, (total + 49) // 50))
            meta = {"page": page, "total": total}
            query = query.offset((page - 1) * 50)
        rows = await conn.execute(query.order_by(*order).limit(50))
        return {
            **meta,
            "data": [
                {
                    "message_id": str(row.message_id),
                    "connection_id": str(row.connection_id),
                    "subject": row.subject,
                    "sender_address": row.sender_address,
                    "received_at": row.received_at.isoformat(),
                    "header_only": row.header_only,
                    "is_read": None if row.header_only else row.is_read,
                    "attachment_count": None if row.header_only else row.attachment_count,
                    "recipient_addresses": None
                    if row.header_only
                    else list(row.recipient_addresses),
                }
                for row in rows
            ],
        }
