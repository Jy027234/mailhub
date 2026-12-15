import io
from email.message import EmailMessage
from struct import pack
from typing import Any

import pytest

from mailhub import mime


def extract(data: bytes, filename: str = "table.xlsx") -> dict[str, Any]:
    message = EmailMessage()
    message.set_content("Body")
    message.add_attachment(data, maintype="application", subtype="octet-stream", filename=filename)
    message.add_attachment("After", filename="note.txt")
    result = mime.extract_message(message.as_bytes())
    assert result["attachments"][1]["text"].strip() == "After"
    return result


def workbook() -> bytes:
    openpyxl = pytest.importorskip("openpyxl")
    pytest.importorskip("defusedxml")
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "订单"
    sheet.append(["货号", None, "数量"])
    sheet["C3"] = 0
    sheet["D3"] = "=SUM(C3)"
    book.create_sheet("明细").append(["一\n二", False])
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def test_xlsx_coordinates_and_no_formula_evaluation() -> None:
    result = extract(workbook(), "表.XLSX")
    attachment = result["attachments"][0]
    assert attachment["status"] == "extracted"
    assert (
        attachment["text"]
        == "[工作表 订单]\n1\t货号\t\t数量\n3\t\t\t0\n[工作表 明细]\n1\t一 二\tFalse"
    )


def test_xls_biff8() -> None:
    pytest.importorskip("xlrd")

    def record(tag: int, payload: bytes = b"") -> bytes:
        return pack("<HH", tag, len(payload)) + payload

    def bof(kind: int) -> bytes:
        return record(0x809, pack("<HHHHII", 0x600, kind, 0xDBB, 1996, 0, 0))

    end = record(10)
    name = b"Items"
    offset = len(bof(5)) + 12 + len(name) + len(end)
    boundsheet = record(0x85, pack("<IBBBB", offset, 0, 0, len(name), 0) + name)
    label = record(0x204, pack("<HHHHB", 0, 1, 0, 5, 0) + b"Hello")
    data = bof(5) + boundsheet + end + bof(16) + label + end
    attachment = extract(data, "old.xls")["attachments"][0]
    assert attachment["status"] == "extracted"
    assert attachment["text"] == "[工作表 Items]\n1\t\tHello"


@pytest.mark.parametrize(
    ("limit", "issue", "status"),
    [
        ("MAX_ZIP_EXPANDED_BYTES", "xlsx_zip_expansion_limit", "unreadable"),
        ("MAX_EXCEL_ROWS", "excel_row_limit", "truncated"),
        ("MAX_EXCEL_COLUMNS", "excel_column_limit", "truncated"),
        ("MAX_EXCEL_SHEETS", "excel_sheet_limit", "truncated"),
        ("MAX_SOURCE_CHARS", "text_truncated_size_limit", "truncated"),
    ],
)
def test_excel_limits(monkeypatch: pytest.MonkeyPatch, limit: str, issue: str, status: str) -> None:
    monkeypatch.setattr(mime, limit, 8 if limit == "MAX_SOURCE_CHARS" else 1)
    result = extract(workbook())
    attachment = result["attachments"][0]
    assert issue in result["issues"]
    assert attachment["status"] == status
    assert len(attachment["text"]) <= mime.MAX_SOURCE_CHARS


def test_corrupt_workbook() -> None:
    result = extract(b"PK broken")
    assert "excel_unreadable" in result["issues"]
    assert result["attachments"][0]["status"] == "unreadable"
