from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from mailhub.api import create_app
from mailhub.connectors.sandbox import SandboxConnector
from mailhub.domain import (
    CandidateType,
    MailActionCandidate,
    MailMessageProjection,
    MailThread,
    ProviderName,
    digest_text,
)
from mailhub.service import MailService
from mailhub.storage import InMemoryMailRepository


@pytest.mark.asyncio
async def test_unified_thread_page_is_scope_bound_stable_and_filterable() -> None:
    repository = InMemoryMailRepository()
    service = MailService(repository, connectors={ProviderName.SANDBOX: SandboxConnector()})
    first_connection = await service.create_connection(
        tenant_id="tenant-inbox",
        subject_id="owner-inbox",
        provider=ProviderName.SANDBOX,
        email_address="first@example.test",
        credential_ref="fixture-first",
    )
    second_connection = await service.create_connection(
        tenant_id="tenant-inbox",
        subject_id="owner-inbox",
        provider=ProviderName.SANDBOX,
        email_address="second@example.test",
        credential_ref="fixture-second",
    )
    now = datetime(2026, 7, 29, 0, 0, tzinfo=UTC)
    first_thread = MailThread(
        thread_id=uuid4(),
        tenant_id="tenant-inbox",
        connection_id=first_connection.connection_id,
        provider_thread_ref="thread-first",
        normalized_subject="Project RFQ",
        participant_addresses=("buyer@example.test", "first@example.test"),
        latest_at=now,
        message_count=1,
    )
    second_thread = MailThread(
        thread_id=uuid4(),
        tenant_id="tenant-inbox",
        connection_id=second_connection.connection_id,
        provider_thread_ref="thread-second",
        normalized_subject="Routine notice",
        participant_addresses=("notice@example.test", "second@example.test"),
        latest_at=now - timedelta(minutes=1),
        message_count=1,
    )
    await repository.save_thread(first_thread)
    await repository.save_thread(second_thread)
    first_body = "RFQ with attachment"
    second_body = "Routine"
    first_message = MailMessageProjection(
        message_id=uuid4(),
        tenant_id="tenant-inbox",
        connection_id=first_connection.connection_id,
        thread_id=first_thread.thread_id,
        provider_message_ref="message-first",
        internet_message_id=None,
        sender_address="buyer@example.test",
        recipient_addresses=("first@example.test",),
        subject="Project RFQ",
        received_at=now,
        body_text=first_body,
        content_sha256=digest_text(first_body),
        labels=("important", "project"),
        attachment_count=2,
        is_read=False,
    )
    second_message = MailMessageProjection(
        message_id=uuid4(),
        tenant_id="tenant-inbox",
        connection_id=second_connection.connection_id,
        thread_id=second_thread.thread_id,
        provider_message_ref="message-second",
        internet_message_id=None,
        sender_address="notice@example.test",
        recipient_addresses=("second@example.test",),
        subject="Routine notice",
        received_at=now - timedelta(minutes=1),
        body_text=second_body,
        content_sha256=digest_text(second_body),
        is_read=True,
    )
    await repository.save_message(first_message)
    await repository.save_message(second_message)
    candidate = MailActionCandidate(
        candidate_id=uuid4(),
        tenant_id="tenant-inbox",
        subject_id="owner-inbox",
        message_id=first_message.message_id,
        candidate_type=CandidateType.PROJECT,
        payload={"project_hint": "航材采购"},
        evidence=({"locator": "body:1"},),
        confidence=0.9,
    )
    await repository.save_candidate(candidate)

    page = await service.list_thread_page(
        tenant_id="tenant-inbox", subject_id="owner-inbox", limit=1
    )
    assert len(page.items) == 1
    assert page.items[0].account_email == "first@example.test"
    assert page.items[0].unread is True
    assert page.items[0].important is True
    assert page.items[0].has_attachment is True
    assert page.items[0].candidate_count == 1
    assert page.items[0].project_hint == "航材采购"
    assert page.has_more is True
    assert page.next_cursor is not None

    next_page = await service.list_thread_page(
        tenant_id="tenant-inbox",
        subject_id="owner-inbox",
        limit=1,
        cursor=page.next_cursor,
    )
    assert [item.thread_id for item in next_page.items] == [second_thread.thread_id]
    assert next_page.next_cursor is None

    assert [
        item.thread_id
        for item in (
            await service.list_thread_page(
                tenant_id="tenant-inbox",
                subject_id="owner-inbox",
                has_attachment=True,
            )
        ).items
    ] == [first_thread.thread_id]
    assert [
        item.thread_id
        for item in (
            await service.list_thread_page(
                tenant_id="tenant-inbox",
                subject_id="owner-inbox",
                candidate=True,
            )
        ).items
    ] == [first_thread.thread_id]

    with pytest.raises(ValueError, match="thread_cursor_scope_mismatch"):
        await service.list_thread_page(
            tenant_id="tenant-inbox",
            subject_id="owner-inbox",
            cursor=page.next_cursor,
            unread=True,
        )


@pytest.mark.asyncio
async def test_thread_page_scans_past_200_threads_and_keeps_tie_order() -> None:
    repository = InMemoryMailRepository()
    service = MailService(repository, connectors={ProviderName.SANDBOX: SandboxConnector()})
    connection = await service.create_connection(
        tenant_id="tenant-many-threads",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address="many@example.test",
        credential_ref="fixture",
    )
    now = datetime(2026, 7, 29, tzinfo=UTC)
    threads = tuple(
        MailThread(
            thread_id=uuid4(),
            tenant_id="tenant-many-threads",
            connection_id=connection.connection_id,
            provider_thread_ref=f"thread-{index}",
            normalized_subject=f"Thread {index}",
            participant_addresses=("many@example.test",),
            latest_at=now - timedelta(minutes=index // 2),
            message_count=0,
        )
        for index in range(205)
    )
    for thread in threads:
        await repository.save_thread(thread)
    expected = sorted(threads, key=lambda item: (item.latest_at, item.thread_id), reverse=True)
    seen: list[UUID] = []
    cursor = None
    while True:
        page = await service.list_thread_page(
            tenant_id="tenant-many-threads", subject_id="owner", limit=100, cursor=cursor
        )
        seen.extend(item.thread_id for item in page.items)
        if not page.has_more:
            assert page.next_cursor is None
            break
        assert page.next_cursor is not None
        cursor = page.next_cursor
    assert seen == [item.thread_id for item in expected]

    oldest = expected[-1]
    await repository.save_message(
        MailMessageProjection(
            message_id=uuid4(),
            tenant_id="tenant-many-threads",
            connection_id=connection.connection_id,
            thread_id=oldest.thread_id,
            provider_message_ref="oldest-unread",
            internet_message_id=None,
            sender_address="sender@example.test",
            recipient_addresses=("many@example.test",),
            subject="oldest",
            received_at=oldest.latest_at,
            body_text="unread",
            content_sha256=digest_text("unread"),
            is_read=False,
        )
    )
    filtered = await service.list_thread_page(
        tenant_id="tenant-many-threads", subject_id="owner", limit=1, unread=True
    )
    assert [item.thread_id for item in filtered.items] == [oldest.thread_id]
    assert filtered.has_more is False


@pytest.mark.asyncio
async def test_thread_page_uses_all_messages_and_candidates_beyond_prior_caps() -> None:
    repository = InMemoryMailRepository()
    service = MailService(repository, connectors={ProviderName.SANDBOX: SandboxConnector()})
    connection = await service.create_connection(
        tenant_id="tenant-deep-thread",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address="deep@example.test",
        credential_ref="fixture",
    )
    now = datetime(2026, 7, 29, tzinfo=UTC)
    thread = MailThread(
        thread_id=uuid4(),
        tenant_id="tenant-deep-thread",
        connection_id=connection.connection_id,
        provider_thread_ref="deep-thread",
        normalized_subject="Deep thread",
        participant_addresses=("deep@example.test",),
        latest_at=now,
        message_count=10_001,
    )
    await repository.save_thread(thread)
    for index in range(10_000):
        await repository.save_message(
            MailMessageProjection(
                message_id=uuid4(),
                tenant_id="tenant-deep-thread",
                connection_id=connection.connection_id,
                thread_id=thread.thread_id,
                provider_message_ref=f"read-{index}",
                internet_message_id=None,
                sender_address="sender@example.test",
                recipient_addresses=("deep@example.test",),
                subject="Read",
                received_at=now,
                body_text="read",
                content_sha256=digest_text("read"),
                is_read=True,
            )
        )
    oldest_message = MailMessageProjection(
        message_id=uuid4(),
        tenant_id="tenant-deep-thread",
        connection_id=connection.connection_id,
        thread_id=thread.thread_id,
        provider_message_ref="oldest-unread",
        internet_message_id=None,
        sender_address="sender@example.test",
        recipient_addresses=("deep@example.test",),
        subject="Oldest",
        received_at=now - timedelta(days=1),
        body_text="unread",
        content_sha256=digest_text("unread"),
        labels=("important",),
        attachment_count=1,
        is_read=False,
    )
    await repository.save_message(oldest_message)
    for index in range(201):
        await repository.save_candidate(
            MailActionCandidate(
                candidate_id=uuid4(),
                tenant_id="tenant-deep-thread",
                subject_id="owner",
                message_id=oldest_message.message_id,
                candidate_type=CandidateType.PROJECT,
                payload={"project_hint": "Deep project"},
                evidence=(),
                confidence=0.9,
                created_at=now + timedelta(seconds=index),
                updated_at=now + timedelta(seconds=index),
            )
        )
    page = await service.list_thread_page(
        tenant_id="tenant-deep-thread",
        subject_id="owner",
        limit=1,
        unread=True,
        important=True,
        has_attachment=True,
        project=True,
        candidate=True,
    )
    assert [item.thread_id for item in page.items] == [thread.thread_id]
    assert page.items[0].candidate_count == 201
    assert page.items[0].project_hint == "Deep project"
    assert page.has_more is False


@pytest.mark.asyncio
async def test_search_connection_filter_applies_before_limit_and_enforces_owner_scope() -> None:
    repository = InMemoryMailRepository()
    service = MailService(repository, connectors={ProviderName.SANDBOX: SandboxConnector()})
    first = await service.create_connection(
        tenant_id="tenant-search-accounts",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address="first@example.test",
        credential_ref="fixture-first",
    )
    second = await service.create_connection(
        tenant_id="tenant-search-accounts",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address="second@example.test",
        credential_ref="fixture-second",
    )
    foreign = await service.create_connection(
        tenant_id="tenant-search-accounts",
        subject_id="other",
        provider=ProviderName.SANDBOX,
        email_address="other@example.test",
        credential_ref="fixture-other",
    )
    now = datetime(2026, 7, 29, tzinfo=UTC)
    for index, connection in enumerate((first, second, foreign)):
        thread_id = uuid4()
        await repository.save_thread(
            MailThread(
                thread_id=thread_id,
                tenant_id="tenant-search-accounts",
                connection_id=connection.connection_id,
                provider_thread_ref=f"search-thread-{index}",
                normalized_subject="RFQ",
                participant_addresses=(connection.email_address,),
                latest_at=now - timedelta(minutes=index),
                message_count=1,
            )
        )
        await repository.save_message(
            MailMessageProjection(
                message_id=uuid4(),
                tenant_id="tenant-search-accounts",
                connection_id=connection.connection_id,
                thread_id=thread_id,
                provider_message_ref=f"search-message-{index}",
                internet_message_id=None,
                sender_address="sender@example.test",
                recipient_addresses=(connection.email_address,),
                subject="RFQ",
                received_at=now - timedelta(minutes=index),
                body_text="RFQ",
                content_sha256=digest_text("RFQ"),
            )
        )
    scoped = await service.search_messages(
        tenant_id="tenant-search-accounts",
        subject_id="owner",
        query="RFQ",
        limit=1,
        connection_id=second.connection_id,
    )
    assert [item.connection_id for item in scoped] == [second.connection_id]
    denied = await service.search_messages(
        tenant_id="tenant-search-accounts",
        subject_id="owner",
        query="RFQ",
        connection_id=foreign.connection_id,
    )
    assert denied == ()

    client = TestClient(create_app(service))
    headers = {"X-MailHub-Tenant": "tenant-search-accounts", "X-MailHub-Subject": "owner"}
    response = client.get(
        f"/v1/mail/search?q=RFQ&limit=1&connection_id={second.connection_id}", headers=headers
    )
    assert response.status_code == 200
    assert [item["connection_id"] for item in response.json()["data"]] == [
        str(second.connection_id)
    ]
    forbidden = client.get(
        f"/v1/mail/search?q=RFQ&connection_id={foreign.connection_id}", headers=headers
    )
    assert forbidden.status_code == 200
    assert forbidden.json()["data"] == []

    extra_thread_id = uuid4()
    await repository.save_thread(
        MailThread(
            thread_id=extra_thread_id,
            tenant_id="tenant-search-accounts",
            connection_id=second.connection_id,
            provider_thread_ref="search-extra",
            normalized_subject="Literal marker",
            participant_addresses=(second.email_address,),
            latest_at=now,
            message_count=2,
        )
    )
    for subject, labels in (("100%_ literal", ()), ("Label only", ("speciallabel",))):
        await repository.save_message(
            MailMessageProjection(
                message_id=uuid4(),
                tenant_id="tenant-search-accounts",
                connection_id=second.connection_id,
                thread_id=extra_thread_id,
                provider_message_ref=f"literal-{subject}",
                internet_message_id=None,
                sender_address="sender@example.test",
                recipient_addresses=(second.email_address,),
                subject=subject,
                received_at=now,
                body_text=subject,
                content_sha256=digest_text(subject),
                labels=labels,
            )
        )
    for query in ("%", "_", "speciallabel"):
        matches = await service.search_messages(
            tenant_id="tenant-search-accounts",
            subject_id="owner",
            query=query,
            connection_id=second.connection_id,
        )
        assert len(matches) == 1
        assert matches[0].subject == ("Label only" if query == "speciallabel" else "100%_ literal")


@pytest.mark.asyncio
async def test_thread_page_ignores_message_with_mismatched_connection() -> None:
    repository = InMemoryMailRepository()
    service = MailService(repository, connectors={ProviderName.SANDBOX: SandboxConnector()})
    first = await service.create_connection(
        tenant_id="tenant-mismatch",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address="first@example.test",
        credential_ref="first",
    )
    second = await service.create_connection(
        tenant_id="tenant-mismatch",
        subject_id="owner",
        provider=ProviderName.SANDBOX,
        email_address="second@example.test",
        credential_ref="second",
    )
    now = datetime(2026, 7, 29, tzinfo=UTC)
    thread = MailThread(
        thread_id=uuid4(),
        tenant_id="tenant-mismatch",
        connection_id=first.connection_id,
        provider_thread_ref="thread",
        normalized_subject="Subject",
        participant_addresses=(first.email_address,),
        latest_at=now,
        message_count=0,
    )
    await repository.save_thread(thread)
    await repository.save_message(
        MailMessageProjection(
            message_id=uuid4(),
            tenant_id="tenant-mismatch",
            connection_id=second.connection_id,
            thread_id=thread.thread_id,
            provider_message_ref="wrong-account",
            internet_message_id=None,
            sender_address="sender@example.test",
            recipient_addresses=(second.email_address,),
            subject="Subject",
            received_at=now,
            body_text="unread",
            content_sha256=digest_text("unread"),
            is_read=False,
        )
    )
    page = await service.list_thread_page(
        tenant_id="tenant-mismatch", subject_id="owner", unread=True
    )
    assert page.items == ()
