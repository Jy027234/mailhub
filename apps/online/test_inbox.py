import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from inbox import recent_messages
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from zhiziagent_core_sdk import PlatformPrincipal

USER = PlatformPrincipal("alice", "tenant1", "member", ("mail.read",), ("mailhub",))


def test_unsafe_message_table_blocks_query():
    repo = MagicMock(spec=SqlAlchemyMailRepository)
    conn = AsyncMock()
    repo._connect.return_value.__aenter__.return_value = conn
    conn.scalar.return_value = False
    with pytest.raises(HTTPException) as error:
        asyncio.run(recent_messages(repo, USER))
    assert error.value.status_code == 503
    assert error.value.detail == "mailhub_database_not_ready"
    conn.execute.assert_not_awaited()


def test_summary_projection_and_transaction_scope():
    repo = MagicMock(spec=SqlAlchemyMailRepository)
    conn = AsyncMock()
    repo._connect.return_value.__aenter__.return_value = conn
    conn.scalar.return_value = True
    row = SimpleNamespace(
        message_id=uuid4(),
        connection_id=uuid4(),
        subject="Hello",
        sender_address="bob@example.org",
        received_at=datetime(2026, 1, 1, tzinfo=UTC),
        is_read=False,
        attachment_count=1,
        recipient_addresses=("alice@example.org",),
        header_only=False,
    )
    conn.execute.return_value = [row]
    result = asyncio.run(recent_messages(repo, USER))
    repo._connect.assert_called_once_with(tenant_id="tenant1", subject_id="alice")
    query = conn.execute.await_args.args[0]
    assert set(query.selected_columns.keys()) == set(vars(row))
    assert result == {
        "data": [
            {
                "message_id": str(row.message_id),
                "connection_id": str(row.connection_id),
                "subject": "Hello",
                "sender_address": "bob@example.org",
                "received_at": "2026-01-01T00:00:00+00:00",
                "is_read": False,
                "header_only": False,
                "attachment_count": 1,
                "recipient_addresses": ["alice@example.org"],
            }
        ]
    }
