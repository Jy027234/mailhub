from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Select

from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository


class RecordingConnection:
    def __init__(self) -> None:
        self.statements: list[Select[Any]] = []

    async def execute(self, statement: Select[Any]) -> "RecordingResult":
        self.statements.append(statement)
        return RecordingResult()


class RecordingResult:
    def mappings(self) -> tuple[()]:
        return ()


@pytest.mark.asyncio
async def test_postgres_search_compiles_label_match_literal_escaping_and_account_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = RecordingConnection()

    @asynccontextmanager
    async def fake_connect(
        self: SqlAlchemyMailRepository, *, tenant_id: str, subject_id: str | None = None
    ) -> AsyncIterator[RecordingConnection]:
        del self
        assert (tenant_id, subject_id) == ("tenant", "owner")
        yield connection

    monkeypatch.setattr(SqlAlchemyMailRepository, "_connect", fake_connect)
    repository = object.__new__(SqlAlchemyMailRepository)
    connection_id = uuid4()
    assert (
        await repository.search_messages(
            tenant_id="tenant",
            subject_id="owner",
            query=r"100%_\RFQ",
            limit=1,
            connection_id=connection_id,
        )
        == ()
    )

    compiled = connection.statements[0].compile(
        dialect=postgresql.dialect()  # type: ignore[no-untyped-call]
    )
    sql = str(compiled)
    assert "unnest(mail_messages.labels)" in sql
    assert "ESCAPE" in sql
    assert "mail_messages.connection_id =" in sql
    assert connection_id in compiled.params.values()
    assert r"%100\%\_\\RFQ%" in compiled.params.values()
