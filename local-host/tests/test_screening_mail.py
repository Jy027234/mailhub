"""Read-only email detail access for saved resume-screening results."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from local_host.config import HostSettings
from local_host.resume_screening import ScreeningError, ScreeningService
from local_host.screening_mail import (
    MAX_HTML_BODY_BYTES,
    MAX_INLINE_IMAGE_BYTES,
    _parsed_cache_key,
    _raw_cache_key,
    raw_mail,
    read_mail,
)
from local_host.stores import LocalStores
from local_host.screening_store import mailbox_scope
from mailhub.connectors.imap_inventory import ImapInventoryError


@pytest.fixture()
def settings(tmp_path: Path) -> HostSettings:
    return HostSettings(
        service_token="screening-test-service-token-0123456789",
        encryption_secret="screening-test-encryption-secret-0123456789",
        database_path=tmp_path / "screening.db",
        mailhub_api_url="http://127.0.0.1:8000",
        gmail_enabled=False,
        gmail_client_id="",
        gmail_client_secret="",
        gmail_redirect_uri="http://127.0.0.1:8090/oauth/gmail/callback",
        gmail_scopes=(),
        ai_gateway_url=None,
        ai_gateway_model="screening-test-model",
        ai_gateway_api_key="test-api-key-not-used",
    )


class FakeReader:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        self.calls: list[tuple[str, str, int, int]] = []
        self.error: Exception | None = None

    def fetch_by_uid(
        self,
        _credential: dict[str, str],
        folder_ref: str,
        uid_validity: str,
        uid: int,
        *,
        max_bytes: int,
    ) -> bytes:
        self.calls.append((folder_ref, uid_validity, uid, max_bytes))
        if self.error is not None:
            raise self.error
        return self.raw


@pytest.fixture()
def screening(settings: HostSettings) -> ScreeningService:
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    stores.initialize()
    credential_ref = stores.store_imap_credential(
        tenant_id="b4-tenant",
        subject_id="b4-user",
        username="screening@example.test",
        password="application-password-test-only",
    )
    service = ScreeningService(settings, stores)
    service.initialize()
    service.store.set_config(
        "account",
        {
            "email_address": "screening@example.test",
            "imap_host": "imap.example.test",
            "imap_port": 993,
            "credential_ref": credential_ref,
            "folders": [{"name": "INBOX", "folder_ref": "INBOX"}],
        },
    )
    return service


def _raw_message() -> bytes:
    return (
        "From: Candidate <candidate@example.test>\r\n"
        "To: Hiring Team <hiring@example.test>\r\n"
        "Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        "Subject: Resume detail\r\n"
        "Message-ID: <resume@example.test>\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        "\r\n"
        "Synthetic message body."
    ).encode()


def _html_message() -> bytes:
    return (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: HTML resume\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="part-boundary"\r\n'
        b"\r\n"
        b"--part-boundary\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><body><p>Synthetic HTML text</p><script>discard me</script></body></html>\r\n"
        b"--part-boundary\r\n"
        b"Content-Type: image/png\r\n"
        b"Content-Disposition: attachment; filename=photo.png\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        b"aGVsbG8=\r\n"
        b"--part-boundary--\r\n"
    )


def _save_job(service: ScreeningService, *, job_id: str = "job-1") -> None:
    account = service.store.config("account")
    assert account is not None
    service.store.save_job(
        {
            "id": job_id,
            "status": "completed",
            "created_at": "2026-11-15T12:00:00+00:00",
            "account_email": "screening@example.test",
            "account_scope": mailbox_scope(account),
            "coverage": [{"folder": "INBOX", "uid_validity": "77"}],
            "results": [
                {
                    "id": "result-1",
                    "source": {
                        "folder": "INBOX",
                        "uid": 101,
                        "subject": "Saved subject",
                        "date": "Sun, 15 Nov 2026 12:00:00 +0000",
                    },
                }
            ],
        }
    )


def _fake_reader(
    monkeypatch: pytest.MonkeyPatch, service: ScreeningService, raw: bytes
) -> FakeReader:
    reader = FakeReader(raw)
    monkeypatch.setattr(service, "reader", lambda _account: reader)
    return reader


@pytest.mark.asyncio
async def test_cached_extraction_and_raw_source_are_reused_and_truncation_is_visible(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    raw = _html_message()
    reader = _fake_reader(monkeypatch, service, raw)
    email_address = "screening@example.test"
    parsed_key = _parsed_cache_key(email_address, "INBOX", "77", 101)
    raw_key = _raw_cache_key(email_address, "INBOX", "77", 101)
    service.store.cache(
        parsed_key,
        {
            "subject": "Cached subject",
            "sender": "Cached sender",
            "date": "Cached date",
            "body_text": "Bounded body excerpt",
            "attachments": [
                {
                    "name": "resume.pdf",
                    "mime": "application/pdf",
                    "text": "Bounded attachment excerpt",
                    "status": "truncated",
                }
            ],
            "issues": ["text_truncated_size_limit", "pdf_page_limit"],
        },
    )

    def extraction_must_not_run(_raw: bytes) -> dict[str, Any]:
        pytest.fail("cached extraction should be reused")

    monkeypatch.setattr(
        "local_host.screening_mail.extract_message", extraction_must_not_run
    )
    detail = await read_mail(service, "job-1", "result-1")
    original = await raw_mail(service, "job-1", "result-1")

    assert detail == {
        "subject": "Cached subject",
        "sender": "Cached sender",
        "to": "Hiring Team <hiring@example.test>",
        "date": "Cached date",
        "body_text": "Bounded body excerpt",
        "body_html": "<html><body><p>Synthetic HTML text</p><script>discard me</script></body></html>",
        "inline_images": {},
        "attachments": [
            {
                "name": "resume.pdf",
                "mime": "application/pdf",
                "text": "Bounded attachment excerpt",
                "status": "truncated",
            }
        ],
        "issues": ["text_truncated_size_limit", "pdf_page_limit"],
        "truncated": True,
    }
    assert original == raw
    assert len(reader.calls) == 1
    assert reader.calls[0][:3] == ("INBOX", "77", 101)
    assert "raw_base64" in (service.store.cached(raw_key) or {})


@pytest.mark.asyncio
async def test_html_is_returned_and_image_attachment_remains_an_attachment(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    raw = _html_message()
    reader = _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")
    original = await raw_mail(service, "job-1", "result-1")

    assert detail["body_text"] == "Synthetic HTML text"
    assert (
        detail["body_html"]
        == "<html><body><p>Synthetic HTML text</p><script>discard me</script></body></html>"
    )
    assert detail["inline_images"] == {}
    assert "<p>" not in detail["body_text"]
    assert "discard me" not in detail["body_text"]
    assert detail["to"] == "Hiring Team <hiring@example.test>"
    assert detail["attachments"] == [
        {
            "name": "photo.png",
            "mime": "image/png",
            "text": "",
            "status": "needs_ocr",
        }
    ]
    assert "image_attachment_needs_ocr" in detail["issues"]
    assert detail["truncated"] is False
    assert original == raw
    assert len(reader.calls) == 1


@pytest.mark.asyncio
async def test_related_cid_images_are_returned_as_bounded_raster_data_uris(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    image = b"\x89PNG\r\n\x1a\ninline image"
    encoded_image = base64.b64encode(image)
    encoded_vector = base64.b64encode(b"<svg></svg>")
    raw = (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: Related HTML\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="related-boundary"; '
        b'start="<root@example.test>"\r\n\r\n'
        b"--related-boundary\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-ID: <root@example.test>\r\n\r\n"
        b'<html><body><img src="cid:logo@example.test"></body></html>\r\n'
        b"--related-boundary\r\n"
        b"Content-Type: image/png\r\n"
        b"Content-ID: <logo@example.test>\r\n"
        b"Content-Disposition: inline; filename=logo.png\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + encoded_image
        + b"\r\n--related-boundary\r\n"
        b"Content-Type: image/svg+xml\r\n"
        b"Content-ID: <vector@example.test>\r\n"
        b"Content-Disposition: inline\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + encoded_vector
        + b"\r\n--related-boundary--\r\n"
    )
    _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")

    assert (
        detail["body_html"]
        == '<html><body><img src="cid:logo@example.test"></body></html>'
    )
    assert detail["inline_images"] == {
        "logo@example.test": f"data:image/png;base64,{encoded_image.decode('ascii')}"
    }
    assert "vector@example.test" not in detail["inline_images"]
    assert any(
        a.get("inline") and a["mime"] == "image/png" for a in detail["attachments"]
    )


@pytest.mark.asyncio
async def test_html_alternative_is_selected_without_replacing_cached_plain_text(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    html = "<html><body><p>Rich layout</p></body></html>"
    raw = (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: Alternative HTML\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="alternative-boundary"\r\n\r\n'
        b"--alternative-boundary\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Plain body remains available.\r\n"
        b"--alternative-boundary\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        + html.encode("utf-8")
        + b"\r\n--alternative-boundary--\r\n"
    )
    _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")

    assert detail["body_text"] == "Plain body remains available."
    assert detail["body_html"] == html
    assert detail["inline_images"] == {}


@pytest.mark.asyncio
async def test_forwarded_message_attachment_is_not_selected_as_html_body(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    raw = (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: Forwarded HTML\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="mixed-boundary"\r\n\r\n'
        b"--mixed-boundary\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"The attached email contains another message.\r\n"
        b"--mixed-boundary\r\n"
        b"Content-Type: message/rfc822\r\n"
        b"Content-Disposition: attachment; filename=forwarded.eml\r\n\r\n"
        b"From: Other Sender <other@example.test>\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><body>Forwarded HTML must stay an attachment.</body></html>\r\n"
        b"--mixed-boundary--\r\n"
    )
    _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")

    assert detail["body_html"] is None
    assert detail["inline_images"] == {}
    assert detail["body_text"] == "The attached email contains another message."


@pytest.mark.asyncio
async def test_oversized_inline_image_is_skipped_and_reported(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    encoded_image = base64.b64encode(b"x" * (MAX_INLINE_IMAGE_BYTES + 1))
    raw = (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: Large related image\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="related-boundary"\r\n\r\n'
        b"--related-boundary\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b'<html><body><img src="cid:large@example.test"></body></html>\r\n'
        b"--related-boundary\r\n"
        b"Content-Type: image/png\r\n"
        b"Content-ID: <large@example.test>\r\n"
        b"Content-Disposition: inline\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + encoded_image
        + b"\r\n--related-boundary--\r\n"
    )
    _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")

    assert (
        detail["body_html"]
        == '<html><body><img src="cid:large@example.test"></body></html>'
    )
    assert detail["inline_images"] == {}
    assert "screening_inline_image_size_limit" in detail["issues"]


@pytest.mark.asyncio
async def test_non_utf8_html_charset_is_decoded(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    html = "<html><body><p>中文邮件正文</p></body></html>"
    payload = base64.b64encode(html.encode("gbk"))
    raw = (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: GBK HTML\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/html; charset=gbk\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + payload + b"\r\n"
    )
    _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")

    assert detail["body_html"] == html
    assert detail["body_text"] == "中文邮件正文"
    assert detail["inline_images"] == {}


@pytest.mark.asyncio
async def test_oversized_html_is_omitted_whole_and_reported(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    raw = (
        b"From: Candidate <candidate@example.test>\r\n"
        b"To: Hiring Team <hiring@example.test>\r\n"
        b"Date: Sun, 15 Nov 2026 12:00:00 +0000\r\n"
        b"Subject: Large HTML\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><body>" + b"x" * (MAX_HTML_BODY_BYTES + 1) + b"</body></html>"
    )
    _fake_reader(monkeypatch, service, raw)

    detail = await read_mail(service, "job-1", "result-1")

    assert detail["body_html"] is None
    assert detail["inline_images"] == {}
    assert "screening_html_body_size_limit" in detail["issues"]
    assert detail["body_text"].startswith("x")
    assert "<html>" not in detail["body_text"]


@pytest.mark.asyncio
async def test_unknown_job_or_result_returns_safe_not_found_without_fetch(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    reader = _fake_reader(monkeypatch, service, _raw_message())

    with pytest.raises(ScreeningError, match="screening_job_not_found"):
        await read_mail(service, "missing-job", "result-1")
    _save_job(service)
    with pytest.raises(ScreeningError, match="screening_message_not_found"):
        await raw_mail(service, "job-1", "missing-result")
    with pytest.raises(ScreeningError, match="screening_message_not_found"):
        await read_mail(service, "job-1", "missing-result")

    assert reader.calls == []


@pytest.mark.asyncio
async def test_changed_account_and_missing_credential_fail_before_reader_access(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    reader = _fake_reader(monkeypatch, service, _raw_message())
    account = service.store.config("account")
    assert account is not None

    account["email_address"] = "different@example.test"
    service.store.set_config("account", account)
    with pytest.raises(ScreeningError, match="screening_job_not_found"):
        await raw_mail(service, "job-1", "result-1")
    with pytest.raises(ScreeningError, match="screening_job_not_found"):
        await read_mail(service, "job-1", "result-1")

    account["email_address"] = "screening@example.test"
    account["credential_ref"] = ""
    service.store.set_config("account", account)
    with pytest.raises(ScreeningError, match="mailbox_credential_unavailable"):
        await raw_mail(service, "job-1", "result-1")
    with pytest.raises(ScreeningError, match="mailbox_credential_unavailable"):
        await read_mail(service, "job-1", "result-1")
    assert reader.calls == []


@pytest.mark.asyncio
async def test_legacy_job_requires_verified_scope_even_with_cached_original(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = screening.store
    original = store.config("account")
    assert original
    _save_job(screening)
    job = store.job("job-1")
    assert job
    del job["account_scope"]
    store.save_job(job)
    reader = _fake_reader(monkeypatch, screening, _raw_message())
    key = _raw_cache_key(original["email_address"], "INBOX", "77", 101)
    store.cache(key, {"raw_base64": base64.b64encode(_raw_message()).decode()})
    assert store.job("job-1") is None and not store.jobs()
    assert list(store.legacy_inventory()) == [("job", "job-1", job["created_at"])]
    with pytest.raises(ScreeningError, match="screening_job_not_found"):
        await raw_mail(screening, "job-1", "result-1")
    store.restore_legacy(
        "job",
        "job-1",
        email_address=original["email_address"],
        imap_host=original["imap_host"],
        imap_port=original["imap_port"],
    )
    assert await raw_mail(screening, "job-1", "result-1") == _raw_message()
    store.set_config("account", {**original, "imap_port": 1993})
    assert store.job("job-1") is None and not store.jobs()
    with pytest.raises(ScreeningError, match="screening_job_not_found"):
        await read_mail(screening, "job-1", "result-1")
    assert not reader.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["job", "cache"])
async def test_switch_after_job_or_cache_lookup_never_returns_old_raw(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    store = screening.store
    original = store.config("account")
    assert original
    _save_job(screening)
    key = _raw_cache_key(original["email_address"], "INBOX", "77", 101)
    store.cache(key, {"raw_base64": base64.b64encode(_raw_message()).decode()})
    method = "job" if phase == "job" else "cached"
    lookup = getattr(store, method)

    def switch(key: str) -> Any:
        result = lookup(key)
        store.set_config("account", {**original, "imap_host": "new.example.test"})
        return result

    monkeypatch.setattr(store, method, switch)
    with pytest.raises(ScreeningError, match="screening_account_changed"):
        await raw_mail(screening, "job-1", "result-1")


@pytest.mark.asyncio
async def test_uidvalidity_from_saved_coverage_is_checked_and_changed_source_is_not_found(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = screening
    _save_job(service)
    reader = _fake_reader(monkeypatch, service, _raw_message())
    reader.error = ImapInventoryError("imap_uidvalidity_changed")

    with pytest.raises(ScreeningError, match="screening_message_not_found"):
        await raw_mail(service, "job-1", "result-1")

    assert reader.calls == [("INBOX", "77", 101, 25 * 1024 * 1024)]


async def test_verified_reconnect_keeps_workspace_but_isolates_other_mailboxes(
    screening: ScreeningService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from local_host import resume_screening
    from local_host.personal import Personal
    from local_host.project_tracking import discovery_key
    from local_host.screening_chat import ScreeningChat

    service = screening
    store = service.store
    _save_job(service)
    account = store.config("account")
    assert account
    chat = ScreeningChat(service)
    personal = Personal(service, None)

    def keys():
        return (
            chat.conversations.key(),
            personal.key(),
            discovery_key(store.config("account")),
        )

    original = keys()
    store.set_config(original[1], {"paused": True})

    def list_folders(auth):
        if auth["password"] == "bad":
            raise RuntimeError("invalid")
        return [SimpleNamespace(name="INBOX", folder_ref="INBOX", selectable=True)]

    monkeypatch.setattr(
        service, "reader", lambda a: SimpleNamespace(list_folders=list_folders)
    )
    monkeypatch.setattr(
        resume_screening, "imap_endpoint", lambda *args: ("imap.example.test", 993)
    )
    with pytest.raises(RuntimeError, match="invalid"):
        await service.connect(account["email_address"], "bad")
    assert store.config("account") == account
    await service.connect(account["email_address"], "rotated")
    assert keys() == original
    assert service.credential(store.config("account"))["password"] == "rotated"
    await service.connect("other@example.test", "another")
    assert all(a != b for a, b in zip(keys(), original, strict=True))
    assert store.jobs() == [] and store.job("job-1") is None
    assert chat._current_job({"messages": []}, {"job_id": "job-1"}) == (None, None)
    with pytest.raises(ScreeningError, match="screening_job_not_found"):
        service.cancel("job-1")
    await service.connect(account["email_address"], "rotated-again")
    assert keys() == original and personal.state()["paused"]
    assert store.jobs()[0]["id"] == "job-1"
