"""End-to-end parser checks using synthetic files and MailHub's private SDK."""

import io
import json
import os
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

import pytest

HOST = Path(__file__).resolve().parents[1]
RUNTIME = HOST / "data/runtime/parsecore-7f8a83c"
PYTHON = RUNTIME / "venv/Scripts/python.exe"
WORKER = HOST / "scripts/parsecore_worker.py"
pytestmark = pytest.mark.skipif(
    not PYTHON.is_file(), reason="ParseCore runtime not installed"
)


def extract(suffix, data):
    with tempfile.TemporaryDirectory(dir=RUNTIME) as temp:
        proc = subprocess.run(
            [PYTHON, "-I", WORKER, suffix],
            input=data,
            capture_output=True,
            check=True,
            timeout=30,
            env={"TMP": temp, "TEMP": temp, "SYSTEMROOT": os.environ["SYSTEMROOT"]},
        )
        assert not list(Path(temp).iterdir())
        assert not proc.stderr
        result = json.loads(proc.stdout.decode("utf-8"))
        assert set(result) == {"text", "pages", "tables", "engine", "status"}
        return result


def test_worksheet_headings_tables_and_truncation():
    workbook = pytest.importorskip("openpyxl").Workbook()
    workbook.active.title = "报价"
    workbook.active.append(["批次 18"])
    workbook.active.append(["型号", "数量"])
    workbook.active.append(["AB-123", 42])
    workbook.create_sheet("备注").append(["下月发货"])
    data = io.BytesIO()
    workbook.save(data)
    reply = extract(".xlsx", data.getvalue())
    assert reply["status"] == "extracted"
    assert reply["pages"] == reply["tables"] == 2
    assert all(
        term in reply["text"]
        for term in ("报价", "批次 18", "AB-123", "42", "备注", "下月发货")
    )
    workbook.active.append(["a" * 30_000, "b" * 30_000])
    data = io.BytesIO()
    workbook.save(data)
    reply = extract(".xlsx", data.getvalue())
    assert reply["status"] == "partial"
    assert len(reply["text"]) == 50_000


def test_legacy_xls():
    # BIFF2 worksheet with a LABEL cell in A1.
    def record(code, body):
        return struct.pack("<HH", code, len(body)) + body

    data = record(9, struct.pack("<HH", 2, 16)) + record(4, b"\0" * 7 + b"\x06AB-123")
    reply = extract(".xls", data + record(10, b""))
    assert reply["status"] == "extracted"
    assert "AB-123" in reply["text"]


def test_docx_empty_title_is_not_evidence():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p/></w:body></w:document>",
        )
    for suffix, payload in [
        (".docx", data.getvalue()),
        (".pdf", b"private broken document"),
    ]:
        reply = extract(suffix, payload)
        assert reply["status"] == "unreadable"
        assert reply["text"] == ""


@pytest.mark.parametrize("suffix", [".png", ".gif", ".pdf"])
def test_ocr_and_blank_image(suffix):
    image = pytest.importorskip("PIL.Image")
    draw = pytest.importorskip("PIL.ImageDraw")
    font = pytest.importorskip("PIL.ImageFont")
    sample = image.new("RGB", (800, 180), "white")
    if suffix == ".png":
        blank = io.BytesIO()
        sample.save(blank, format="PNG")
        reply = extract(suffix, blank.getvalue())
        assert reply["status"] == "unreadable"
        assert reply["text"] == ""
    draw.Draw(sample).text(
        (20, 30), "INVOICE 123456", fill="black", font=font.truetype("arial.ttf", 74)
    )
    data = io.BytesIO()
    sample.save(data, format=suffix[1:].upper(), resolution=144)
    reply = extract(suffix, data.getvalue())
    assert reply["status"] == "extracted"
    assert "123456" in reply["text"]
    assert reply["pages"] == 1
