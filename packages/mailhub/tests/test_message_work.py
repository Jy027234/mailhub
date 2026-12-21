from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from mailhub.autonomy import MailAutonomyCoordinator
from mailhub.connectors.sandbox import SandboxConnector
from mailhub.domain import CandidateType, ProviderName, digest_text, utc_now
from mailhub.intelligence import IntelligenceResult
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository
from mailhub.ports import ProviderMessage
from mailhub.service import MailService
from mailhub.storage import InMemoryMailRepository, RepositoryConflictError

BODY = (
    "Project: AL-42 Task: T-9 is due 2026-08-01. "
    "This decision records a durable supplier qualification outcome and the "
    "follow-up evidence required by the project team. "
)


def delivery(index: int, body: str = BODY) -> ProviderMessage:
    return ProviderMessage(
        provider_message_ref=f"delivery-{index}",
        provider_thread_ref=f"thread-{index}",
        internet_message_id=f"<{index}@example.test>",
        sender_address="supplier@example.test",
        recipient_addresses=("owner@example.test",),
        subject="Supplier qualification",
        received_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index),
        body_text=body,
        body_object_ref=None,
        content_sha256=digest_text(body),
    )


async def mailbox(service: MailService, address: str = "owner@example.test") -> UUID:
    connection = await service.create_connection(
        tenant_id="tenant",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address=address,
        credential_ref="sandbox",
    )
    return connection.connection_id


async def test_oldest_first_backlog_survives_new_coordinators_and_empty_pages() -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    connectors = {ProviderName.SANDBOX: connector}
    service = MailService(repository, connectors=connectors)
    account = await mailbox(service)
    for index in reversed(range(25)):
        await connector.seed(delivery(index, BODY if not index else "Thank you"))
    await service.sync_connection(tenant_id="tenant", subject_id="owner", connection_id=account)
    expected = sorted(repository.messages.values(), key=lambda item: item.received_at)
    ids: list[UUID] = []
    for remaining in (15, 5, 0, 0):
        coordinator = MailAutonomyCoordinator(MailService(repository, connectors=connectors))
        run = await coordinator.run_one(
            tenant_id="tenant", subject_id="owner", connection_id=account, message_limit=10
        )
        assert run.status == "completed"
        assert run.sync_result["fetched_count"] == 0
        assert run.sync_result["analysis_pending_count"] == remaining
        assert run.sync_result["analysis_oldest_pending_at"] == (
            expected[-remaining].received_at.isoformat() if remaining else None
        )
        ids.extend(run.analyzed_message_ids)
    assert ids == [item.message_id for item in expected]
    assert any(
        item.message_id == ids[0] and item.candidate_type == CandidateType.PROJECT
        for item in repository.candidates.values()
    )


async def test_partial_parse_keeps_available_proposals_and_surfaces_manual_review() -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    service = MailService(repository, connectors={ProviderName.SANDBOX: connector})
    account = await mailbox(service)
    await connector.seed(replace(delivery(1), parse_issues=("unsupported_attachment",)))
    coordinator = MailAutonomyCoordinator(service)
    for attempt in range(2):
        run = await coordinator.run_one(
            tenant_id="tenant", subject_id="owner", connection_id=account
        )
        assert run.sync_result["analysis_pending_count"] == 0
        assert run.sync_result["analysis_review_count"] == 1
        assert bool(run.candidate_ids) is (attempt == 0)
        assert bool(run.analyzed_message_ids) is (attempt == 0)


@pytest.mark.usefixtures("advancing_queue_clock")
async def test_retry_is_per_delivery_and_does_not_block_neighbors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    service = MailService(repository, connectors={ProviderName.SANDBOX: connector})
    account = await mailbox(service)
    for index in range(3):
        await connector.seed(delivery(index))
    await service.sync_connection(tenant_id="tenant", subject_id="owner", connection_id=account)
    first, second, third = repository.messages
    original = service.analyze_message
    calls: list[UUID] = []

    async def fail_once(*, tenant_id: str, subject_id: str, message_id: UUID) -> IntelligenceResult:
        calls.append(message_id)
        if message_id == first and len(calls) == 1:
            raise RuntimeError("private provider data")
        return await original(tenant_id=tenant_id, subject_id=subject_id, message_id=message_id)

    monkeypatch.setattr(service, "analyze_message", fail_once)
    coordinator = MailAutonomyCoordinator(service)
    partial = await coordinator.run_one(
        tenant_id="tenant", subject_id="owner", connection_id=account, message_limit=2
    )
    assert partial.status == "failed"
    assert partial.analyzed_message_ids == (second,)
    assert partial.sync_result["analysis_pending_count"] == 2
    assert partial.sync_result["analysis_retry_count"] == 1
    assert "private provider data" not in str(repository.autonomy_runs)
    final = await coordinator.run_one(
        tenant_id="tenant", subject_id="owner", connection_id=account, message_limit=3
    )
    assert final.status == "completed"
    assert final.analyzed_message_ids == (third, first)
    assert calls == [first, second, third, first]
    assert final.sync_result["analysis_pending_count"] == 0


async def test_proposals_match_authorized_source_even_outside_recent_candidate_window() -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    service = MailService(repository, connectors={ProviderName.SANDBOX: connector})
    account = await mailbox(service)
    other = await mailbox(service, "second@example.test")
    for item in (
        delivery(1),
        replace(delivery(2), internet_message_id=delivery(1).internet_message_id),
        replace(
            delivery(3, BODY + " More detail."), internet_message_id=delivery(1).internet_message_id
        ),
        replace(delivery(4), internet_message_id=None),
        replace(delivery(5), internet_message_id=None),
        replace(
            delivery(6),
            internet_message_id=delivery(1).internet_message_id,
            sender_address="other@example.test",
        ),
    ):
        await connector.seed(item)
    for connection_id in (account, other):
        await service.sync_connection(
            tenant_id="tenant", subject_id="owner", connection_id=connection_id
        )
    assert len(repository.messages) == 12
    first, copy, *distinct = list(repository.messages)[:6]
    other_first = list(repository.messages)[6]

    async def analyze(message_id: UUID) -> None:
        await service.analyze_message(tenant_id="tenant", subject_id="owner", message_id=message_id)

    await asyncio.gather(analyze(first), analyze(copy))
    originals = list(repository.candidates.values())
    assert len(originals) == 3
    assert len({item.message_id for item in originals}) == 1
    for item_id in (*distinct, other_first):
        await analyze(item_id)
    projects = [
        item
        for item in repository.candidates.values()
        if item.candidate_type == CandidateType.PROJECT
    ]
    assert len(projects) == 6
    for _ in range(201):
        await repository.save_candidate(
            replace(projects[-1], candidate_id=uuid4(), created_at=utc_now())
        )
    count = len(repository.candidates)
    await analyze(first)
    await analyze(copy)
    assert len(repository.candidates) == count


class FlakyPublisher:
    def __init__(self) -> None:
        self.attempts: list[Mapping[str, object]] = []

    async def publish(self, event: Mapping[str, object]) -> None:
        if event["event_type"] == "mail.message.observed":
            self.attempts.append(event)
            if len(self.attempts) == 1:
                raise TimeoutError()


@pytest.mark.usefixtures("advancing_queue_clock")
async def test_observed_failure_replays_once_after_cursor_advance_and_restart() -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    events = FlakyPublisher()

    def host() -> MailService:
        return MailService(
            repository, connectors={ProviderName.SANDBOX: connector}, event_publisher=events
        )

    account = await mailbox(host())
    await connector.seed(delivery(1))
    await connector.seed(delivery(2))
    for expected in (2, 3, 3):
        await host().sync_connection(tenant_id="tenant", subject_id="owner", connection_id=account)
        assert len(events.attempts) == expected
    await connector.seed(delivery(1))
    replay = await host().sync_connection(
        tenant_id="tenant", subject_id="owner", connection_id=account
    )
    assert replay["duplicate_count"] == 1
    failed, succeeded, retried = events.attempts
    assert failed == retried
    assert failed["event_id"] != succeeded["event_id"]
    assert BODY not in str(events.attempts)


@pytest.mark.usefixtures("advancing_queue_clock")
async def test_full_sync_pages_cannot_starve_failed_observations() -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    events = FlakyPublisher()
    service = MailService(
        repository, connectors={ProviderName.SANDBOX: connector}, event_publisher=events
    )
    account = await mailbox(service)
    for index in (1, 2, 3):
        await connector.seed(delivery(index))
        await service.sync_connection(
            tenant_id="tenant", subject_id="owner", connection_id=account, limit=1
        )
    failed, retried, next_event = events.attempts
    assert failed == retried and failed != next_event


async def test_observed_work_waits_for_a_strictly_later_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tick = datetime(2026, 1, 2, tzinfo=UTC)
    monkeypatch.setattr("mailhub.storage.utc_now", lambda: tick)
    monkeypatch.setattr("mailhub.service.utc_now", lambda: tick)
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    events = FlakyPublisher()
    service = MailService(
        repository, connectors={ProviderName.SANDBOX: connector}, event_publisher=events
    )
    account = await mailbox(service)
    await connector.seed(delivery(1))
    # Same-tick enqueue and retry must not be reclaimed within the cutoff.
    for expected in (0, 1, 2):
        await service.sync_connection(tenant_id="tenant", subject_id="owner", connection_id=account)
        assert len(events.attempts) == expected
        tick += timedelta(microseconds=1)
    assert events.attempts[0] == events.attempts[1]


async def test_claim_checks_scope_and_expired_worker_cannot_overwrite_new_lease() -> None:
    repository = InMemoryMailRepository()
    connector = SandboxConnector()
    service = MailService(repository, connectors={ProviderName.SANDBOX: connector})
    account = await mailbox(service)
    await connector.seed(delivery(1))
    await service.sync_connection(tenant_id="tenant", subject_id="owner", connection_id=account)
    for tenant, subject, connection in (
        ("other", "owner", account),
        ("tenant", "other", account),
        ("tenant", "owner", uuid4()),
    ):
        assert (
            await repository.claim_message_work(
                tenant_id=tenant,
                subject_id=subject,
                connection_id=connection,
                kind="analysis",
                as_of=utc_now(),
                lease_seconds=5,
            )
            is None
        )
    old = await repository.claim_message_work(
        tenant_id="tenant",
        subject_id="owner",
        connection_id=account,
        kind="analysis",
        as_of=utc_now(),
        lease_seconds=5,
    )
    assert old is not None
    current = await repository.claim_message_work(
        tenant_id="tenant",
        subject_id="owner",
        connection_id=account,
        kind="analysis",
        as_of=old.lease_until + timedelta(seconds=1),
        lease_seconds=60,
    )
    assert current is not None
    with pytest.raises(RepositoryConflictError):
        await repository.finish_message_work(old, outcome="completed")
    await repository.finish_message_work(current, outcome="completed")


async def test_postgres_work_queries_scope_legacy_failures_and_lock_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries: list[str] = []

    class RecordingConnection:
        async def execute(self, statement: Any) -> MagicMock:
            sql = statement.compile(
                dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
                compile_kwargs={"literal_binds": True},
            )
            queries.append(str(sql))
            result = MagicMock()
            result.mappings.return_value.first.return_value = None
            return result

    @asynccontextmanager
    async def begin(
        self: SqlAlchemyMailRepository, *, tenant_id: str, subject_id: str
    ) -> AsyncIterator[RecordingConnection]:
        assert (tenant_id, subject_id) == ("tenant", "owner")
        yield RecordingConnection()

    monkeypatch.setattr(SqlAlchemyMailRepository, "_begin", begin)
    repository = object.__new__(SqlAlchemyMailRepository)
    account = uuid4()
    for kind in ("analysis", "observed"):
        await repository.claim_message_work(
            tenant_id="tenant",
            subject_id="owner",
            connection_id=account,
            kind=kind,
            as_of=utc_now(),
            lease_seconds=60,
        )
    analysis, legacy, observed = queries
    for sql in queries:
        assert "mail_messages.tenant_id = 'tenant'" in sql
        assert "mail_connections.subject_id = 'owner'" in sql
        assert str(account) in sql
    assert "mail.event.publish_failed" in legacy and "mail.message.observed" in legacy
    assert "observed_pending IS NULL" in legacy
    assert "FOR UPDATE SKIP LOCKED" in analysis and "FOR UPDATE SKIP LOCKED" in observed
    assert "analysis_status IN ('pending', 'retry')" in analysis
