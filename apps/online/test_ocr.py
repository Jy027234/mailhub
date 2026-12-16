"""No live mailboxes or OCR services. Use synthetic parts and in-memory transport."""

import re
from email.message import EmailMessage
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import ocr
import pytest
from fastapi import HTTPException
from mail_detail import _attachment
from mailhub.mime import MAX_SOURCE_CHARS
from zhiziagent_core_sdk import PlatformPrincipal


@pytest.fixture
def config():
    return ocr.OcrConfig("https://parsecore.test/", "synthetic-api-key")


@pytest.fixture
def viewer():
    return PlatformPrincipal(str(uuid4()), str(uuid4()), "member", ("mail.read",), ("mailhub",))


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://parsecore.test", ""),
        ("", "key"),
        ("http://parsecore.test", "key"),
        ("https://login@parsecore.test", "key"),
        ("https://parsecore.test/path", "key"),
        ("https://parsecore.test?query", "key"),
        ("http://localhost:99999", "key"),
        ("https://parsecore.test", "key\r\nheader"),
    ],
)
def test_reject_invalid_configuration(url, key):
    with pytest.raises(ValueError, match="^mailhub_ocr_config_invalid$"):
        ocr.OcrConfig(url, key)


@pytest.mark.asyncio
async def test_disabled_and_busy_skip_mailbox(viewer, config):
    assert not ocr.OcrConfig().enabled
    assert ocr.OcrConfig("http://127.0.0.1:8090", "key").enabled
    assert config.api_key not in repr(config)
    detail = AsyncMock()
    check = AsyncMock()
    mid = uuid4()
    with pytest.raises(HTTPException, match="ocr_disabled"):
        await ocr.extract_attachment(detail, viewer, mid, 1, check, ocr.OcrConfig())
    with pytest.raises(HTTPException, match="attachment_not_found"):
        await ocr.extract_attachment(detail, viewer, mid, 0, check, config)
    async with config._slots, config._slots:
        with pytest.raises(HTTPException, match="ocr_busy"):
            await ocr.extract_attachment(detail, viewer, mid, 1, check, config)
    detail._fetch.assert_not_awaited()


def test_selector_rejects_oversize_unsupported_forged_and_missing(monkeypatch):
    monkeypatch.setattr(ocr, "_extract", _attachment)
    monkeypatch.setattr("mail_detail.MAX_OCR_BYTES", 16)
    message = EmailMessage()
    message.set_content("body")
    message.add_attachment(b"%PDF-" + b"x" * 12, maintype="application", subtype="pdf")
    message.add_attachment(b"<svg/>", maintype="image", subtype="svg+xml")
    message.add_attachment(b"%PDF-wrong type", maintype="image", subtype="png")
    message.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf")
    message.add_attachment(b"\xff\xd8\xff", maintype="image", subtype="jpeg")
    raw = message.as_bytes()
    for index, expected in [(1, 413), (2, 415), (3, 415), (6, 404)]:
        with pytest.raises(HTTPException) as failure:
            ocr._select(raw, index)
        assert failure.value.status_code == expected
    assert ocr._select(raw, 4) == ("application/pdf", b"%PDF-1.4")
    assert ocr._select(raw, 5) == ("image/jpeg", b"\xff\xd8\xff")


@pytest.fixture
def transport(monkeypatch):
    handler = Mock()
    client = httpx.AsyncClient

    def in_memory(**options):
        assert options == {"trust_env": False, "follow_redirects": False, "timeout": 30}
        return client(transport=httpx.MockTransport(handler), **options)

    monkeypatch.setattr(httpx, "AsyncClient", in_memory)
    return handler


@pytest.mark.asyncio
async def test_parsecore_upload_and_result(config, viewer, transport):
    names = []

    def recognize(request):
        assert request.method == "POST" and request.url == "https://parsecore.test/v1/parse"
        assert request.headers["x-api-key"] == config.api_key
        assert request.headers["accept-encoding"] == "identity"
        body = request.content
        name = re.search(rb'filename="(mail-[0-9a-f]{32}\.pdf)"', body)[1].decode()
        names.append(name)
        assert b'name="enable_ocr"\r\n\r\ntrue' in body
        assert b'name="file";' in body and body.count(b"filename=") == 1
        assert b"Content-Type: application/pdf\r\n\r\n%PDF-synthetic" in body
        assert viewer.user_id.encode() not in body and viewer.tenant_id.encode() not in body
        return httpx.Response(
            200,
            json={
                "file_name": name,
                "mime_type": "application/pdf",
                "total_pages": 2,
                "pages": [
                    {"text": "测试\x00", "tables_markdown": ["| 表格 |"]},
                    {"text": "文字", "ocr_error_reasons": ["hidden"]},
                ],
                "metadata": {"internal": "private"},
            },
        )

    transport.side_effect = recognize
    for _ in range(2):
        result = await ocr._recognize(config, viewer, "application/pdf", b"%PDF-synthetic")
        assert result == {"text": "测试\n\n| 表格 |\n\n文字", "status": "partial"}
    assert len(set(names)) == 2


def test_result_bounds_and_empty_pages():
    for value, status in [("", "unreadable"), ("ABC", "extracted"), ("x" * 100001, "truncated")]:
        payload = {
            "file_name": "test.png",
            "mime_type": "image/png",
            "total_pages": 1,
            "pages": [{"text": value}],
        }
        result = ocr._result(payload, "test.png", "image/png")
        assert result == {"text": value[:MAX_SOURCE_CHARS], "status": status}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.ReadTimeout("private"), 504),
        (httpx.Response(307, headers={"location": "https://external.test"}), 502),
        (httpx.Response(413), 413),
        (httpx.Response(429), 429),
        (httpx.Response(500, text="private"), 502),
        (httpx.Response(200, content=b'{"file_name":"private"}'), 502),
        (httpx.Response(200, content=b"x" * (ocr._MAX_RESPONSE + 1)), 502),
    ],
)
async def test_failure_redaction_no_retry_or_redirect(config, viewer, transport, response, code):
    transport.side_effect = [response]
    with pytest.raises(HTTPException) as failure:
        await ocr._recognize(config, viewer, "application/pdf", b"%PDF-synthetic")
    assert failure.value.status_code == code
    assert "private" not in str(failure.value)
    assert config.api_key not in str(failure.value)
    assert transport.call_count == 1
