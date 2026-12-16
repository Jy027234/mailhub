from __future__ import annotations

import asyncio
import imaplib
import ssl
from collections.abc import Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any
from uuid import UUID

import pytest

from mailhub.connectors import imap_inventory, imap_smtp
from mailhub.connectors.endpoints import imap_endpoint, smtp_endpoint
from mailhub.connectors.imap_smtp import ImapSmtpConnector
from mailhub.connectors.sandbox import SandboxConnector
from mailhub.domain import ConnectionStatus, MailboxConnection, ProviderName
from mailhub.errors import ProviderFailureError
from mailhub.mime import extract_message
from mailhub.ports import ProviderSyncPage
from mailhub.service import MailService
from mailhub.storage import InMemoryMailRepository, InMemoryObjectStore


def _connection() -> MailboxConnection:
    return MailboxConnection(
        connection_id=UUID("00000000-0000-0000-0000-000000000001"),
        tenant_id="00000000-0000-0000-0000-000000000002",
        subject_id="00000000-0000-0000-0000-000000000003",
        provider=ProviderName.IMAP_SMTP,
        email_address="user@example.test",
        credential_ref="credential-test",
        granted_scopes=(),
        status=ConnectionStatus.ACTIVE,
    )


def _raw_message(uid: int) -> bytes:
    return (
        "From: Sender <sender@example.test>\r\n"
        "To: user@example.test\r\n"
        f"Date: {format_datetime(datetime(2026, 11, 1, tzinfo=UTC))}\r\n"
        f"Subject: Message {uid}\r\n"
        f"Message-ID: <{uid}@example.test>\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        f"Body {uid}"
    ).encode()


class _SyncSession:
    def __init__(self, *, condstore: bool, uids_by_search: list[bytes], hwm: int = 50) -> None:
        self.capabilities = (b"IMAP4rev1", b"CONDSTORE") if condstore else (b"IMAP4rev1",)
        self.uids_by_search = uids_by_search
        self.hwm = hwm
        self.search_criteria: list[tuple[str, ...]] = []
        self.commands: list[tuple[str, tuple[str, ...]]] = []

    def login(self, _user: str, _password: str) -> tuple[str, list[bytes]]:
        return "OK", [b"logged in"]

    def capability(self) -> tuple[str, list[bytes]]:
        return "OK", [b" ".join(self.capabilities)]

    def select(self, _mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        assert readonly is True
        return "OK", [b"0"]

    def response(self, key: str) -> tuple[str, list[bytes]]:
        if key == "UIDVALIDITY":
            return "UIDVALIDITY", [b"77"]
        if key == "HIGHESTMODSEQ" and b"CONDSTORE" in self.capabilities:
            return "HIGHESTMODSEQ", [str(self.hwm).encode()]
        return "NO", [None]  # type: ignore[list-item]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        self.commands.append((command.upper(), args))
        if command.lower() == "search":
            self.search_criteria.append(args)
            return "OK", [self.uids_by_search.pop(0)]
        if command.lower() == "fetch":
            uid = int(args[0])
            raw = _raw_message(uid)
            return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}})".encode(), raw)]
        raise AssertionError(command)

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"logout"]


def _sync_page(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cursor: str | None,
    uids: bytes,
    limit: int,
    condstore: bool = False,
    hwm: int = 50,
) -> tuple[ProviderSyncPage, _SyncSession]:
    session = _SyncSession(condstore=condstore, uids_by_search=[uids], hwm=hwm)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *_args, **_kwargs: session)
    connector = ImapSmtpConnector(imap_host="imap.example.test", smtp_host="smtp.example.test")
    page = asyncio.run(
        connector.sync(
            _connection(),
            cursor=cursor,
            limit=limit,
            credential={"username": "user@example.test", "password": "test"},
        )
    )
    return page, session


def test_initial_sync_pages_oldest_uids_before_advancing_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, first_session = _sync_page(monkeypatch, cursor=None, uids=b"101 102 103", limit=2)

    assert [message.provider_message_ref.rsplit(":", 1)[-1] for message in first.messages] == [
        "101",
        "102",
    ]
    state = imap_smtp._parse_cursor_state(first.next_cursor)
    assert state.phase == "baseline"
    assert state.uid == 102
    assert state.bound_uid == 103
    assert "ALL" in first_session.search_criteria[0]
    assert all(
        "BODY.PEEK[]" in args[-1] for command, args in first_session.commands if command == "FETCH"
    )

    second, second_session = _sync_page(monkeypatch, cursor=first.next_cursor, uids=b"103", limit=2)

    assert [message.provider_message_ref.rsplit(":", 1)[-1] for message in second.messages] == [
        "103"
    ]
    assert second.next_cursor == "77:103"
    assert any("UID 103:*" in item for item in second_session.search_criteria[0])


def test_initial_condstore_baseline_holds_modseq_until_last_uid_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = _sync_page(
        monkeypatch,
        cursor=None,
        uids=b"10 20 30",
        limit=2,
        condstore=True,
        hwm=50,
    )
    state = imap_smtp._parse_cursor_state(first.next_cursor)
    assert state.phase == "baseline"
    assert state.target_modseq == 50

    second, _ = _sync_page(
        monkeypatch,
        cursor=first.next_cursor,
        uids=b"30",
        limit=2,
        condstore=True,
        hwm=55,
    )

    assert second.next_cursor == "77:30:50"


def test_modseq_change_pages_resume_by_uid_and_keep_fixed_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = _sync_page(
        monkeypatch,
        cursor="77:30:50",
        uids=b"10 20 30",
        limit=2,
        condstore=True,
        hwm=60,
    )
    state = imap_smtp._parse_cursor_state(first.next_cursor)
    assert state.phase == "changes"
    assert state.uid == 20
    assert state.modseq == 50
    assert state.target_modseq == 60

    second, session = _sync_page(
        monkeypatch,
        cursor=first.next_cursor,
        uids=b"30",
        limit=2,
        condstore=True,
        hwm=70,
    )

    assert second.next_cursor == "77:30:60"
    search_arguments = " ".join(session.search_criteria[0])
    assert "MODSEQ 51" in search_arguments
    assert "UID 21:*" in search_arguments

    # A lower UID changed after the fixed target was captured.  The next cycle
    # starts at target+1 without a UID lower bound, so the update is retained.
    third, session = _sync_page(
        monkeypatch,
        cursor=second.next_cursor,
        uids=b"10",
        limit=2,
        condstore=True,
        hwm=70,
    )
    assert third.messages[0].provider_message_ref.endswith(":10")
    assert any("MODSEQ 61" in item for item in session.search_criteria[0])


@pytest.mark.parametrize("cursor", ["x:1", "77:nope", "imap1.%%%"])
def test_imap_cursor_rejects_malformed_state(cursor: str) -> None:
    with pytest.raises(ProviderFailureError, match="imap_cursor_invalid"):
        imap_smtp._parse_cursor_state(cursor)


class _InventorySession:
    def __init__(
        self,
        *,
        status_counts: list[int],
        uids: tuple[int, ...],
        bodies: dict[int, bytes] | None = None,
        reported_sizes: dict[int, int] | None = None,
        literal_lengths: dict[int, int] | None = None,
    ) -> None:
        self.status_counts = status_counts
        self.uids = uids
        self.bodies = bodies or {}
        self.reported_sizes = reported_sizes or {}
        self.literal_lengths = literal_lengths or {}
        self.status_calls = 0
        self.commands: list[tuple[str, tuple[str, ...]]] = []
        self.selected_readonly = False

    def login(self, _user: str, _password: str) -> tuple[str, list[bytes]]:
        return "OK", [b"logged in"]

    def status(self, _mailbox: str, _items: str) -> tuple[str, list[bytes]]:
        count = self.status_counts[min(self.status_calls, len(self.status_counts) - 1)]
        self.status_calls += 1
        return "OK", [f"INBOX (MESSAGES {count} UIDNEXT 99 UIDVALIDITY 77)".encode()]

    def select(self, _mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected_readonly = readonly
        return "OK", [str(len(self.uids)).encode()]

    def response(self, key: str) -> tuple[str, list[bytes]]:
        if key == "UIDVALIDITY":
            return "UIDVALIDITY", [b"77"]
        if key == "UIDNEXT":
            return "UIDNEXT", [b"99"]
        return "NO", [None]  # type: ignore[list-item]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        upper = command.upper()
        self.commands.append((upper, args))
        if upper == "SEARCH":
            return "OK", [b" ".join(str(uid).encode() for uid in self.uids)]
        if upper != "FETCH":
            raise AssertionError(command)
        requested = {int(value) for value in args[0].split(",") if value.isdigit()}
        fields = args[1]
        if "RFC822.SIZE" in fields and "BODY" not in fields:
            metadata_items: list[Any] = []
            for uid in sorted(requested):
                raw = self.bodies.get(uid, b"")
                size = self.reported_sizes.get(uid, len(raw))
                metadata_items.append(f"1 (UID {uid} RFC822.SIZE {size})".encode())
            return "OK", metadata_items
        fetch_items: list[Any] = []
        for uid in sorted(requested):
            raw = self.bodies.get(uid, b"")
            if "HEADER.FIELDS" in fields:
                parsed = (
                    b"From: Candidate <candidate@example.test>\r\n"
                    b"Subject: Resume\r\n"
                    b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
                    b"Message-ID: <resume@example.test>\r\n\r\n"
                )
                fetch_items.append(
                    (
                        (
                            f"1 (UID {uid} RFC822.SIZE {len(raw)} "
                            "BODY[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID)] "
                            f"{{{len(parsed)}}})"
                        ).encode(),
                        parsed,
                    )
                )
            else:
                literal = self.literal_lengths.get(uid, len(raw))
                fetch_items.append(
                    (
                        f"1 (UID {uid} BODY[] {{{literal}}})".encode(),
                        raw,
                    )
                )
        return "OK", fetch_items

    def list(self) -> tuple[str, Sequence[bytes]]:
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Noselect) NIL "&e4BThg-"']

    def logout(self) -> tuple[str, Sequence[bytes]]:
        return "BYE", [b"logout"]


def _inventory_reader(
    monkeypatch: pytest.MonkeyPatch, session: _InventorySession
) -> imap_inventory.ImapMailboxReader:
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *_args, **_kwargs: session)
    return imap_inventory.ImapMailboxReader("imap.example.test")


def test_inventory_reports_status_count_larger_than_provider_visible_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(
        status_counts=[5, 5],
        uids=(101, 102, 103),
        bodies={101: b"x", 102: b"y", 103: b"z"},
    )
    reader = _inventory_reader(monkeypatch, session)

    snapshot = reader.read_headers({"username": "u", "password": "p"}, '"INBOX"')

    assert snapshot.initial_status_message_count == 5
    assert snapshot.selected_exists_count == 3
    assert snapshot.uid_search_count == 3
    assert snapshot.headers_fetched_count == 3
    assert snapshot.known_total_count == 5
    assert snapshot.complete is False
    assert snapshot.coverage_scope == "provider_visible"
    assert "status_count_exceeds_selected" in snapshot.gaps
    assert session.selected_readonly is True
    assert any(
        "BODY.PEEK[HEADER.FIELDS" in args[-1]
        for command, args in session.commands
        if command == "FETCH"
    )


@pytest.mark.parametrize(("validity", "expected"), [("77", [3, 9]), ("78", [3, 7, 9])])
def test_header_delta_backfills_history_and_respects_uidvalidity(
    monkeypatch: pytest.MonkeyPatch,
    validity: str,
    expected: list[int],
) -> None:
    session = _InventorySession(status_counts=[3, 22], uids=(3, 7, 9), bodies={})
    reader = _inventory_reader(monkeypatch, session)
    result = reader.read_new_headers(
        {"username": "u", "password": "p"}, '"INBOX"', validity=validity, registered={7}
    )
    assert [h.uid for h in result.headers] == expected
    assert result.total == 22 and result.visible == 3
    assert session.selected_readonly
    assert all(
        "BODY.PEEK[HEADER.FIELDS" in args[1] for cmd, args in session.commands if cmd == "FETCH"
    )


def test_inventory_complete_snapshot_decodes_headers_without_claiming_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(status_counts=[2, 2], uids=(7, 8), bodies={7: b"x", 8: b"y"})
    reader = _inventory_reader(monkeypatch, session)

    snapshot = reader.read_headers({"username": "u", "password": "p"}, '"INBOX"')

    assert snapshot.complete is True
    assert snapshot.coverage_scope == "provider_visible"
    assert [header.uid for header in snapshot.headers] == [7, 8]
    header = snapshot.headers[0]
    assert header.subject == "Resume"
    assert header.from_address == "candidate@example.test"
    assert header.from_name == "Candidate"
    assert header.message_id == "<resume@example.test>"
    assert header.date == datetime(2026, 11, 15, 12, tzinfo=UTC)


def test_fetch_many_uses_peek_and_returns_per_uid_size_limit_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(
        status_counts=[2],
        uids=(1, 2),
        bodies={1: b"abc", 2: b"too large"},
    )
    reader = _inventory_reader(monkeypatch, session)

    results = reader.fetch_many_by_uid(
        {"username": "u", "password": "p"},
        '"INBOX"',
        "77",
        (1, 2),
        max_bytes=4,
    )

    assert results[0].raw_message == b"abc"
    assert results[0].error_code is None
    assert results[1].error_code == "imap_message_too_large"
    body_fetch = [
        args for command, args in session.commands if command == "FETCH" and "BODY" in args[-1]
    ]
    assert len(body_fetch) == 1
    assert body_fetch[0][0] == "1"
    assert "BODY.PEEK[]" in body_fetch[0][-1]
    assert session.selected_readonly is True


def test_index_session_reuses_login_and_rechecks_validity(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _InventorySession(status_counts=[2], uids=(1, 2), bodies={1: b"a", 2: b"b"})
    reader = _inventory_reader(monkeypatch, client)
    logins = []

    def connect(_: object) -> _InventorySession:
        logins.append(True)
        return client

    monkeypatch.setattr(reader, "_connect", connect)
    session = imap_inventory.BodySession(reader, {"username": "u", "password": "p"})
    try:
        assert session.fetch('"INBOX"', "77", [1])[0].raw_message == b"a"
        assert session.fetch('"INBOX"', "77", [2])[0].raw_message == b"b"
        with pytest.raises(imap_inventory.ImapInventoryError, match="imap_uidvalidity_changed"):
            session.fetch('"INBOX"', "78", [1])
    finally:
        session.close()
    assert len(logins) == 1 and client.selected_readonly
    with pytest.raises(imap_inventory.ImapInventoryError, match="imap_session_closed"):
        session.fetch('"INBOX"', "77", [1])


def test_fetch_many_uses_literal_boundary_when_rfc822_size_is_inaccurate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = b"complete message bytes"
    session = _InventorySession(
        status_counts=[1],
        uids=(1,),
        bodies={1: raw},
        reported_sizes={1: len(raw) - 2},
    )
    reader = _inventory_reader(monkeypatch, session)

    result = reader.fetch_many_by_uid({"username": "u", "password": "p"}, '"INBOX"', "77", (1,))[0]

    assert result.raw_message == raw
    assert result.error_code is None


def test_fetch_many_rejects_bytes_that_do_not_match_literal_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(
        status_counts=[1],
        uids=(1,),
        bodies={1: b"truncated"},
        reported_sizes={1: 7},
        literal_lengths={1: 20},
    )
    reader = _inventory_reader(monkeypatch, session)

    result = reader.fetch_many_by_uid({"username": "u", "password": "p"}, '"INBOX"', "77", (1,))[0]

    assert result.raw_message is None
    assert result.error_code == "imap_fetch_partial"


def test_list_folders_decodes_modified_utf7_and_marks_unselectable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(status_counts=[0], uids=())
    reader = _inventory_reader(monkeypatch, session)

    folders = reader.list_folders({"username": "u", "password": "p"})

    assert folders[0].name == "INBOX"
    assert folders[0].folder_ref == '"INBOX"'
    assert folders[0].selectable is True
    assert folders[1].name == "简历"
    assert folders[1].selectable is False


@pytest.mark.parametrize("folder_ref", ["INBOX unexpected", "INBOX) UID STORE", '"bad"\r\nNOOP'])
def test_inventory_rejects_unquoted_or_controlled_folder_refs(folder_ref: str) -> None:
    with pytest.raises(ValueError, match="imap_folder_ref_invalid"):
        imap_inventory._folder_ref(folder_ref)


def test_read_page_selects_incremental_uids_and_reports_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(
        status_counts=[8],
        uids=(7, 4, 8, 10),
        bodies={7: b"seven", 8: b"eight"},
        literal_lengths={8: 500},
    )
    reader = _inventory_reader(monkeypatch, session)
    credential = {"username": "u", "password": "p"}
    page = reader.read_page(credential, uid_validity="77", after_uid=4, limit=2)
    assert page.uid_validity == "77" and page.has_more
    assert (page.known_total_count, page.uid_search_count) == (8, 4)
    assert session.selected_readonly
    assert [(item.uid, item.raw_message, item.error_code) for item in page.messages] == [
        (7, b"seven", None),
        (8, None, "imap_fetch_partial"),
    ]
    assert session.commands[-1] == ("FETCH", ("7,8", "(UID BODY.PEEK[])"))
    session.literal_lengths.clear()
    assert reader.fetch_by_uid(credential, "INBOX", page.uid_validity, 8) == b"eight"
    historical = reader.read_page(
        credential, uid_validity="77", after_uid=10, registered_uids={4, 8, 10}
    )
    assert [(m.uid, m.raw_message) for m in historical.messages] == [(7, b"seven")]
    session.commands.clear()
    with pytest.raises(imap_inventory.ImapInventoryError, match="imap_uidvalidity_changed"):
        reader.read_page(credential, uid_validity="76", after_uid=7)
    assert session.commands == []


def test_account_provider_owns_both_endpoints() -> None:
    assert imap_endpoint("u@163.com", "imap.gmail.com", 123) == ("imap.163.com", 993)
    assert smtp_endpoint("u@163.com", "smtp.gmail.com", 587) == ("smtp.163.com", 465)
    assert smtp_endpoint("u@corporate.test", "smtp.qiye.163.com", 587) == ("smtp.qiye.163.com", 587)
    with pytest.raises(ValueError, match="imap_host_unconfigured"):
        imap_endpoint("u@corporate.test", "IMAP.GMAIL.COM.")
    with pytest.raises(ValueError, match="smtp_host_unconfigured"):
        smtp_endpoint("u@corporate.test", "smtp.gmail.com")


@pytest.mark.asyncio
async def test_shared_html_and_attachment_evidence_reaches_governed_message() -> None:
    source = EmailMessage()
    source["Subject"] = "Project update"
    source["From"] = "sender@example.test"
    source["To"] = "customer@example.test"
    source["Cc"] = "user@example.test"
    source["Message-ID"] = "<sample@example.test>"
    source.set_content("<style>hidden</style><p>延期至 2026-12-20</p>", subtype="html")
    source.add_attachment("负责人 李明 2026-12-22", filename="owner.txt")
    source.add_attachment(b"unknown", maintype="application", subtype="zip", filename="x.zip")
    raw = source.as_bytes()
    local = extract_message(raw)
    parsed = imap_smtp._parse_message(raw, "77", 5, "INBOX")
    assert parsed.body_text == local["body_text"] == "延期至 2026-12-20"
    assert parsed.cc_addresses == ("user@example.test",)
    assert parsed.attachments == tuple(local["attachments"])
    assert parsed.attachment_count == 2
    assert "attachment_unsupported" in parsed.parse_issues

    connector = SandboxConnector()
    await connector.seed(parsed)
    service = MailService(
        InMemoryMailRepository(),
        connectors={ProviderName.SANDBOX: connector},
        object_store=InMemoryObjectStore(),
    )
    connection = await service.create_connection(
        tenant_id="t",
        subject_id="u",
        provider=ProviderName.SANDBOX,
        email_address="user@example.test",
        credential_ref="test",
    )
    await service.sync_connection(
        tenant_id="t", subject_id="u", connection_id=connection.connection_id
    )
    [stored] = await service.search_messages(tenant_id="t", subject_id="u", query="Project")
    assert stored.body_text is None and stored.body_object_ref
    assert stored.provider_metadata["parse_status"] == "needs_review"
    assert "李明" not in str(stored.provider_metadata)
    content = await service.get_message_content(
        tenant_id="t", subject_id="u", message_id=stored.message_id
    )
    assert "延期至" in content and "owner.txt" in content and "负责人 李明" in content
    assert "x.zip" in content and "unsupported" in content
    result = await service.analyze_message(
        tenant_id="t", subject_id="u", message_id=stored.message_id
    )
    assert "2026-12-22" in result.date_refs


def test_reader_never_authenticates_an_unrelated_account_at_global_gmail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _InventorySession(status_counts=[0], uids=())
    targets: list[tuple[str, int]] = []

    def connect(
        host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float
    ) -> _InventorySession:
        assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
        targets.append((host, port))
        return session

    monkeypatch.setattr(imaplib, "IMAP4_SSL", connect)
    reader = imap_inventory.ImapMailboxReader("imap.gmail.com")
    with pytest.raises(imap_inventory.ImapInventoryError, match="imap_host_unconfigured"):
        reader.list_folders({"username": "u@corporate.test", "password": "test"})
    assert not targets
    reader.list_folders({"username": "u@163.com", "password": "test"})
    assert targets == [("imap.163.com", 993)]


def test_uid_only_range_cannot_replay_last_message(monkeypatch: pytest.MonkeyPatch) -> None:
    page, session = _sync_page(monkeypatch, cursor="77:99", uids=b"99", limit=10)
    assert not page.messages
    assert page.next_cursor == "77:99"
    assert all(command != "FETCH" for command, _ in session.commands)
