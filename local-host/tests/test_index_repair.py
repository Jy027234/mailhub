"""Shared parse cache for incremental tracking and offline mailbox repair."""

from email.message import EmailMessage

import pytest

from local_host import attachment_parser, project_tracking
from local_host.mail_index import cache_missing_parse, load_documents
from local_host.mailbox_view import MailboxIndex
from local_host.screening_mail import _cache_raw, _parsed_cache_key, _raw_cache_key
from local_host.screening_store import cache_identity
from test_mailbox_view import inventory, screening, settings  # noqa: F401


def image_message():
    msg = EmailMessage()
    msg.set_content("Delta evidence")
    msg.add_attachment("Operations schedule", filename="timeline.txt")
    msg.add_attachment(b"picture", maintype="image", subtype="png", filename="map.png")
    return msg.as_bytes()


async def test_tracking_shares_full_parse(screening, inventory, monkeypatch):  # noqa: F811
    account = screening.store.config("account")
    source = ("INBOX", "42", 1)
    ref = dict(folder=source[0], validity=source[1], uid=source[2])
    state = dict(tracking={}, ids={}, sources={}, review=[], report=dict(groups=[]))
    calls = []

    async def review(*args, **kwargs):
        calls.append(kwargs["payload"]["parts"])
        return {"decision": "review"}

    monkeypatch.setattr(project_tracking, "call_structured_model", review)
    await project_tracking.ProjectTracker(screening)._process(
        account, state, inventory.headers[0], "收件", ref, "one", inventory, {}
    )
    docs, pending = load_documents(screening, account, {"one": source})
    assert len(calls) == len(inventory.calls) == 1 and not pending
    assert docs["one"].match("budget") == "正文"
    assert docs["one"].match("年度") == "附件 · Forecast.txt"


async def test_offline_repair_and_upgrade(screening, inventory, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MAILHUB_PARSECORE_URL", "https://parser.invalid")
    calls = []

    def extract(suffix, data):
        calls.append(suffix)
        return dict(text="Map legend", status="extracted")

    monkeypatch.setattr(attachment_parser, "_remote", extract)
    index = MailboxIndex(screening)
    index.ensure()
    await index.task
    scope = cache_identity(index.account)
    source = ("INBOX", "42", 1)
    _cache_raw(screening, _raw_cache_key(scope, *source), image_message())

    def disconnected(_):
        raise OSError("offline")

    monkeypatch.setattr(inventory, "list_folders", disconnected)
    offline = MailboxIndex(screening)
    offline.ensure()
    await offline.task
    await offline.builder
    assert offline.failed and not inventory.batches and not calls
    assert offline.status()["indexed"] == offline.status()["outdated"] == 1
    assert offline.local_matches(index.account, "delta")[0]["match"] == "正文"
    assert offline.local_matches(index.account, "operations")[0]["match"].endswith(
        "timeline.txt"
    )
    key = _parsed_cache_key(scope, *source)
    parsed = screening.store.cached(key)
    assert "parsecore_deferred" in parsed["issues"]
    again = MailboxIndex(screening)
    again.ensure()
    await again.task
    assert again.builder is None and not calls
    await again.control("start")
    await again.builder
    assert calls == [".png"] and again.local_matches(index.account, "legend")
    # Even a concurrent repair must keep the explicitly upgraded version.
    assert cache_missing_parse(
        screening, index.account, key, parsed
    ) == screening.store.cached(key)
    assert "parsecore_deferred" not in screening.store.cached(key)["issues"]
    screening.store.set_config("account", {})
    with pytest.raises(PermissionError):
        cache_missing_parse(screening, index.account, key, parsed)


def test_local_only_attachment_cache_scope(screening, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MAILHUB_PARSECORE_SOCKET", "unused")
    monkeypatch.setattr(
        attachment_parser,
        "_remote",
        lambda *_: dict(text="Verified", status="extracted"),
    )
    raw = image_message()
    full = attachment_parser.parse_mail(screening, raw, "first")

    def forbidden(*args):
        pytest.fail("Local-only extraction must not start a worker or write")

    monkeypatch.setattr(screening.store, "cache", forbidden)
    monkeypatch.setattr(attachment_parser, "_remote", forbidden)
    monkeypatch.setattr(attachment_parser, "_local", forbidden)
    assert (
        attachment_parser.parse_mail(screening, raw, "first", local_only=True) == full
    )
    other = attachment_parser.parse_mail(screening, raw, "second", local_only=True)
    assert other["attachments"][1]["status"] == "needs_ocr"
    assert not other["attachments"][1]["text"]
