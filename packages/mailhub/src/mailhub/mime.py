"""Bounded, read-only extraction of useful text from an RFC 5322 message."""

from __future__ import annotations

import io
import logging
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree

MAX_MESSAGE_BYTES = 25 * 1024 * 1024
MAX_SOURCE_CHARS = 100_000
MAX_PDF_PAGES = 40
MAX_ZIP_ENTRIES = 1_000
MAX_ZIP_EXPANDED_BYTES = 40 * 1024 * 1024
MAX_DOCX_XML_BYTES = 12 * 1024 * 1024
MAX_EXCEL_BYTES = 8 * 1024 * 1024
MAX_EXCEL_SHEETS = 32
MAX_EXCEL_ROWS = 10_000
MAX_EXCEL_COLUMNS = 256
AttachmentReader = Callable[[str, str, bytes], dict[str, Any] | None]


class _HTMLTextParser(HTMLParser):
    """Convert HTML to text while discarding script and style contents."""

    _BLOCKS = {
        "address",
        "article",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._hidden: list[str] = []
        self._stored_chars = 0
        self.truncated = False

    def _append(self, value: str, *, visible_text: bool = False) -> None:
        remaining = MAX_SOURCE_CHARS - self._stored_chars
        if len(value) > remaining:
            if remaining > 0:
                self._chunks.append(value[:remaining])
                self._stored_chars += remaining
            if visible_text and value[remaining:].strip():
                self.truncated = True
            return
        self._chunks.append(value)
        self._stored_chars += len(value)

    def _boundary(self) -> None:
        if self._chunks and not self._chunks[-1].endswith("\n"):
            self._append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._hidden.append(tag)
        if not self._hidden and tag in self._BLOCKS:
            self._boundary()

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            for index in range(len(self._hidden) - 1, -1, -1):
                if self._hidden[index] == tag:
                    del self._hidden[index]
                    break
        if not self._hidden and tag in self._BLOCKS:
            self._boundary()

    def handle_data(self, data: str) -> None:
        if not self._hidden and data:
            self._append(data, visible_text=True)

    def text(self) -> str:
        joined = "".join(self._chunks)
        lines = [re.sub(r"[\t\f\v ]+", " ", line).strip() for line in joined.splitlines()]
        return "\n".join(line for line in lines if line)


def _add_issue(issues: list[str], code: str) -> None:
    if code not in issues:
        issues.append(code)


def _bounded(text: str, issues: list[str], code: str = "text_truncated_size_limit") -> str:
    if len(text) > MAX_SOURCE_CHARS:
        _add_issue(issues, code)
        return text[:MAX_SOURCE_CHARS]
    return text


def _decode_bytes(data: bytes, charset: str | None, issues: list[str]) -> str:
    encoding = charset or "utf-8"
    normalized_encoding = encoding.lower().replace("_", "-")
    if normalized_encoding in {"gb2312", "gb-2312", "gbk"}:
        try:
            return data.decode(encoding, errors="strict")
        except UnicodeDecodeError:
            try:
                return data.decode("gb18030", errors="strict")
            except UnicodeDecodeError:
                pass
    try:
        text = data.decode(encoding, errors="replace")
    except LookupError:
        _add_issue(issues, "text_charset_unknown")
        text = data.decode("utf-8", errors="replace")
    if "\ufffd" in text:
        _add_issue(issues, "text_decode_replacement")
    return text


def _part_bytes(part: Any) -> bytes:
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload
    if payload is None:
        value = part.get_payload()
        if isinstance(value, str):
            return value.encode("utf-8", errors="replace")
    return b""


def _part_text(part: Any, issues: list[str]) -> str:
    text = _part_source_text(part, issues)
    if len(text) > MAX_SOURCE_CHARS:
        text = _bounded(text, issues)
    return text


def _part_source_text(part: Any, issues: list[str]) -> str:
    raw = _part_bytes(part)
    charset = None
    try:
        charset = part.get_content_charset()
    except Exception:
        _add_issue(issues, "text_charset_invalid")
    return _decode_bytes(raw, charset, issues)


def _html_to_text(source: str, issues: list[str]) -> str:
    try:
        parser = _HTMLTextParser()
        for offset in range(0, len(source), 65_536):
            parser.feed(source[offset : offset + 65_536])
            if parser.truncated:
                break
        parser.close()
        if parser.truncated:
            _add_issue(issues, "text_truncated_size_limit")
        return _bounded(parser.text(), issues)
    except Exception:
        _add_issue(issues, "html_parse_failed")
        return ""


def _safe_filename(part: Any) -> str:
    try:
        raw_name = part.get_filename()
    except Exception:
        raw_name = None
    if not raw_name:
        return "attachment"
    name = str(raw_name).replace("\x00", "")
    name = re.split(r"[\\/]", name)[-1]
    name = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:255] or "attachment"


def _is_body_text(part: Any) -> bool:
    try:
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        # Preserve malformed MIME-part handling while keeping this walk type-agnostic.
        part.get_content_type().lower()
        content_type = part.get_content_type().lower()
    except Exception:
        return False
    return (
        disposition != "attachment"
        and not filename
        and content_type in {"text/plain", "text/html"}
        and not part.is_multipart()
    )


def _body_candidates(part: Any, issues: list[str], preserve_plain: bool) -> list[tuple[str, str]]:
    try:
        if part.get_content_disposition() == "attachment" or part.get_filename():
            return []
    except Exception:
        pass
    if _is_body_text(part):
        content_type = part.get_content_type().lower()
        source = (
            _part_source_text(part, issues)
            if content_type == "text/html"
            else _part_text(part, issues)
        )
        text = source.strip()
        if content_type == "text/html":
            text = _html_to_text(text, issues)
        elif text and preserve_plain:
            text = source
        return [(content_type, text)] if text else []

    if not part.is_multipart():
        return []

    try:
        children = list(part.iter_parts())
    except Exception:
        payload = part.get_payload()
        children = payload if isinstance(payload, list) else []

    if part.get_content_subtype().lower() == "alternative":
        alternatives = [_body_candidates(child, issues, preserve_plain) for child in children]
        all_candidates = [candidate for group in alternatives for candidate in group]
        # Plain text is generally the least lossy representation of an alternative.
        for preferred_type in ("text/plain", "text/html"):
            selected = next((item for item in all_candidates if item[0] == preferred_type), None)
            if selected:
                return [selected]
        return all_candidates[:1]

    results: list[tuple[str, str]] = []
    for child in children:
        results.extend(_body_candidates(child, issues, preserve_plain))
    return results


def _walk_parts(part: Any) -> Iterable[Any]:
    try:
        disposition = part.get_content_disposition()
        filename = part.get_filename()
    except Exception:
        disposition, filename = None, None

    if part.is_multipart():
        if disposition == "attachment" or filename:
            yield part
            return
        try:
            children = list(part.iter_parts())
        except Exception:
            payload = part.get_payload()
            children = payload if isinstance(payload, list) else []
        for child in children:
            yield from _walk_parts(child)
        return

    if not _is_body_text(part):
        # Include image parts even when marked inline, so OCR requirements are visible.
        yield part


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _docx_paragraph_text(element: ElementTree.Element) -> str:
    chunks: list[str] = []
    for descendant in element.iter():
        kind = _local_name(descendant.tag)
        if kind == "t" and descendant.text:
            chunks.append(descendant.text)
        elif kind == "tab":
            chunks.append("\t")
        elif kind in {"br", "cr"}:
            chunks.append("\n")
    return "".join(chunks)


def _docx_block_text(element: ElementTree.Element) -> str:
    kind = _local_name(element.tag)
    if kind == "p":
        return _docx_paragraph_text(element)
    if kind == "tbl":
        rows: list[str] = []
        for row in element:
            if _local_name(row.tag) != "tr":
                continue
            cells: list[str] = []
            for cell in row:
                if _local_name(cell.tag) != "tc":
                    continue
                cell_blocks = [text for child in cell if (text := _docx_block_text(child))]
                cells.append("\n".join(cell_blocks))
            rows.append("\t".join(cells))
        return "\n".join(rows)
    # Content controls and custom XML wrappers can surround ordinary blocks.
    blocks = [text for child in element if (text := _docx_block_text(child))]
    return "\n".join(blocks)


def _extract_docx(data: bytes, issues: list[str]) -> tuple[str, str]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                _add_issue(issues, "docx_zip_entry_limit")
                return "", "unreadable"
            if sum(entry.file_size for entry in entries) > MAX_ZIP_EXPANDED_BYTES:
                _add_issue(issues, "docx_zip_expansion_limit")
                return "", "unreadable"
            document = next(
                (entry for entry in entries if entry.filename == "word/document.xml"),
                None,
            )
            if document is None:
                _add_issue(issues, "docx_document_xml_missing")
                return "", "unreadable"
            if document.file_size > MAX_DOCX_XML_BYTES:
                _add_issue(issues, "docx_document_xml_limit")
                return "", "unreadable"
            with archive.open(document, "r") as stream:
                xml_data = stream.read(MAX_DOCX_XML_BYTES + 1)
            if len(xml_data) > MAX_DOCX_XML_BYTES:
                _add_issue(issues, "docx_document_xml_limit")
                return "", "unreadable"
        root = ElementTree.fromstring(xml_data)
        body = next((item for item in root.iter() if _local_name(item.tag) == "body"), root)
        text = "\n".join(block_text for child in body if (block_text := _docx_block_text(child)))
        was_truncated = len(text) > MAX_SOURCE_CHARS
        text = _bounded(text, issues)
        if was_truncated:
            return text, "truncated"
        if not text.strip():
            _add_issue(issues, "docx_no_text")
            return "", "unreadable"
        return text, "extracted"
    except Exception:
        _add_issue(issues, "docx_unreadable")
        return "", "unreadable"


def _excel_text(
    sheets: Iterable[tuple[str, Iterable[Sequence[object]]]], issues: list[str]
) -> tuple[str, str]:
    output = io.StringIO()
    remaining_rows = MAX_EXCEL_ROWS
    truncated = False
    for index, (name, rows) in enumerate(sheets):
        if index >= MAX_EXCEL_SHEETS:
            _add_issue(issues, "excel_sheet_limit")
            truncated = True
            break
        heading = f"[工作表 {name}]\n"
        for number, row in enumerate(rows, 1):
            if not remaining_rows:
                _add_issue(issues, "excel_row_limit")
                return output.getvalue().rstrip(), "truncated"
            remaining_rows -= 1
            if len(row) > MAX_EXCEL_COLUMNS:
                truncated = True
                _add_issue(issues, "excel_column_limit")
            previous = 0
            for column, value in enumerate(row[:MAX_EXCEL_COLUMNS], 1):
                if value is None or value == "":
                    continue
                prefix = "" if previous else f"{heading}{number}"
                heading = ""
                prefix += "\t" * (column - previous)
                previous = column
                remaining = MAX_SOURCE_CHARS - output.tell()
                raw = str(value)
                cell = re.sub(r"[\r\n\t]", " ", raw[:remaining])
                output.write((prefix + cell)[:remaining])
                if len(prefix) + len(raw) > remaining:
                    _add_issue(issues, "text_truncated_size_limit")
                    return output.getvalue().rstrip(), "truncated"
            if previous and output.tell() < MAX_SOURCE_CHARS:
                output.write("\n")
    if not output.tell() and not truncated:
        _add_issue(issues, "excel_no_text")
        return "", "unreadable"
    return output.getvalue().rstrip(), "truncated" if truncated else "extracted"


def _xls_rows(book: Any, index: int) -> Iterable[list[object]]:
    import xlrd  # type: ignore[import-untyped]

    sheet = book.sheet_by_index(index)
    for row_index in range(sheet.nrows):
        values = []
        for cell in sheet.row(row_index):
            value = cell.value
            if cell.ctype == xlrd.XL_CELL_DATE:
                value = xlrd.xldate_as_datetime(value, book.datemode)
            elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                value = bool(value)
            elif cell.ctype == xlrd.XL_CELL_ERROR:
                value = xlrd.error_text_from_code.get(value, "#ERROR")
            values.append(value)
        yield values


def _xls_sheets(book: Any) -> Iterable[tuple[str, Iterable[list[object]]]]:
    for index, name in enumerate(book.sheet_names()):
        yield name, _xls_rows(book, index)
        book.unload_sheet(index)


def _xlsx_sheets(book: Any) -> Iterable[tuple[str, Iterable[Sequence[object]]]]:
    for sheet in book.worksheets:
        # Ignore stale or oversized dimensions. Stream the actual rows instead.
        sheet.reset_dimensions()
        yield sheet.title, sheet.iter_rows(values_only=True)


def _extract_excel(data: bytes, issues: list[str]) -> tuple[str, str]:
    if len(data) > MAX_EXCEL_BYTES:
        _add_issue(issues, "excel_size_limit")
        return "", "unreadable"
    try:
        if data.startswith(b"PK"):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_ZIP_ENTRIES:
                    _add_issue(issues, "xlsx_zip_entry_limit")
                    return "", "unreadable"
                if sum(entry.file_size for entry in entries) > MAX_ZIP_EXPANDED_BYTES:
                    _add_issue(issues, "xlsx_zip_expansion_limit")
                    return "", "unreadable"
                if any(
                    entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or entry.flag_bits & 1
                    for entry in entries
                ):
                    raise ValueError("Unsupported Excel archive")
            import openpyxl  # type: ignore[import-untyped]

            if not openpyxl.DEFUSEDXML:
                raise ImportError("Excel XML protection unavailable")
            with closing(
                openpyxl.load_workbook(
                    io.BytesIO(data), read_only=True, data_only=True, keep_links=False
                )
            ) as book:
                return _excel_text(_xlsx_sheets(book), issues)

        if not data:
            raise ValueError("Empty workbook")
        import xlrd

        with xlrd.open_workbook(
            file_contents=data, on_demand=True, ragged_rows=True, logfile=io.StringIO()
        ) as legacy:
            return _excel_text(_xls_sheets(legacy), issues)
    except ImportError:
        _add_issue(issues, "excel_reader_unavailable")
        return "", "unsupported"
    except Exception:
        _add_issue(issues, "excel_unreadable")
        return "", "unreadable"


def _page_has_image(page: Any, depth: int = 0, seen: set[int] | None = None) -> bool:
    if depth > 4:
        return False
    if seen is None:
        seen = set()
    try:
        resources = page.get("/Resources")
        if hasattr(resources, "get_object"):
            resources = resources.get_object()
        xobjects = resources.get("/XObject") if resources else None
        if xobjects is not None and hasattr(xobjects, "get_object"):
            xobjects = xobjects.get_object()
        if not xobjects:
            return False
        for value in xobjects.values():
            if hasattr(value, "get_object"):
                value = value.get_object()
            marker = id(value)
            if marker in seen:
                continue
            seen.add(marker)
            subtype = str(value.get("/Subtype", ""))
            if subtype == "/Image":
                return True
            if subtype == "/Form" and _page_has_image(value, depth + 1, seen):
                return True
    except Exception:
        return False
    return False


def _extract_pdf(data: bytes, issues: list[str]) -> tuple[str, str]:
    try:
        from pypdf import PdfReader
    except Exception:
        _add_issue(issues, "pdf_reader_unavailable")
        return "", "unsupported"

    logger = logging.getLogger("pypdf")
    previous_level = logger.level
    logger.setLevel(logging.CRITICAL + 1)
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    _add_issue(issues, "pdf_encrypted")
                    return "", "unreadable"
            except Exception:
                _add_issue(issues, "pdf_encrypted")
                return "", "unreadable"

        page_count = len(reader.pages)
        pages_to_read = min(page_count, MAX_PDF_PAGES)
        page_texts: list[str] = []
        image_without_text = False
        failed_page = False
        truncated_text = False
        for index in range(pages_to_read):
            page = reader.pages[index]
            has_image = _page_has_image(page)
            try:
                text = page.extract_text() or ""
            except Exception:
                failed_page = True
                _add_issue(issues, "pdf_page_unreadable")
                continue
            if has_image and not text.strip():
                image_without_text = True
            if text:
                current_length = sum(len(item) for item in page_texts)
                remaining = MAX_SOURCE_CHARS - current_length
                if len(text) > remaining:
                    page_texts.append(text[: max(0, remaining)])
                    truncated_text = True
                    _add_issue(issues, "text_truncated_size_limit")
                    break
                page_texts.append(text)

        result = _bounded("\n\n".join(text for text in page_texts if text.strip()), issues)
        if page_count > MAX_PDF_PAGES:
            _add_issue(issues, "pdf_page_limit")
        if failed_page and not result.strip():
            return result, "unreadable"
        if image_without_text or not result.strip():
            _add_issue(issues, "pdf_needs_ocr")
            return result, "needs_ocr"
        if page_count > MAX_PDF_PAGES or truncated_text:
            return result, "truncated"
        return result, "extracted"
    except Exception:
        _add_issue(issues, "pdf_unreadable")
        return "", "unreadable"
    finally:
        logger.setLevel(previous_level)


def _rtf_to_text(source: str) -> str:
    output: list[str] = []
    skip_stack: list[bool] = []
    skip_group = False
    skip_fallback = 0
    index = 0
    ignored_destinations = {
        "colortbl",
        "datastore",
        "filetbl",
        "fonttbl",
        "generator",
        "info",
        "listtable",
        "listoverridetable",
        "object",
        "pict",
        "revtbl",
        "stylesheet",
        "xmlnstbl",
    }
    while index < len(source):
        char = source[index]
        if char == "{":
            skip_stack.append(skip_group)
            index += 1
            continue
        if char == "}":
            skip_group = skip_stack.pop() if skip_stack else False
            index += 1
            continue
        if char != "\\":
            if not skip_group:
                if skip_fallback:
                    skip_fallback -= 1
                else:
                    output.append(char)
            index += 1
            continue

        if index + 1 >= len(source):
            break
        next_char = source[index + 1]
        if next_char in "\\{}":
            if not skip_group:
                if skip_fallback:
                    skip_fallback -= 1
                else:
                    output.append(next_char)
            index += 2
            continue
        if next_char == "'" and index + 3 < len(source):
            hex_pair = source[index + 2 : index + 4]
            try:
                value = bytes([int(hex_pair, 16)]).decode("cp1252", errors="replace")
                if not skip_group:
                    if skip_fallback:
                        skip_fallback -= 1
                    else:
                        output.append(value)
                index += 4
                continue
            except ValueError:
                pass
        if next_char == "*":
            skip_group = True
            index += 2
            continue
        if next_char.isalpha():
            end = index + 1
            while end < len(source) and source[end].isalpha():
                end += 1
            word = source[index + 1 : end].lower()
            number_end = end
            if number_end < len(source) and source[number_end] == "-":
                number_end += 1
            while number_end < len(source) and source[number_end].isdigit():
                number_end += 1
            number_text = source[end:number_end]
            if number_end < len(source) and source[number_end] == " ":
                number_end += 1
            if word in ignored_destinations:
                skip_group = True
            elif not skip_group:
                if word in {"par", "line"}:
                    output.append("\n")
                elif word == "tab":
                    output.append("\t")
                elif word == "uc" and number_text.lstrip("-").isdigit():
                    skip_fallback = max(0, min(16, int(number_text)))
                elif word == "u" and number_text.lstrip("-").isdigit():
                    codepoint = int(number_text)
                    output.append(chr(codepoint if codepoint >= 0 else codepoint + 65536))
                    skip_fallback = max(skip_fallback, 1)
            index = number_end
            continue

        # RTF control symbols (including escaped nonbreaking spaces) are not visible text.
        if next_char == "~" and not skip_group:
            output.append(" ")
        index += 2

    return "".join(output)


def _legacy_doc(data: bytes, filename: str, issues: list[str]) -> tuple[str, str]:
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        source = data.decode("utf-16", errors="replace")
    else:
        source = data.decode("utf-8", errors="replace")
    probe = source[:4096].lower()
    if "<html" in probe or "<!doctype html" in probe:
        html = _html_to_text(source, issues)
        if html.strip():
            return _bounded(html, issues), "extracted"
    if data.lstrip().startswith(b"{\\rtf") or source.lstrip().startswith("{\\rtf"):
        rtf_source = (
            source
            if source.lstrip().startswith("{\\rtf")
            else data.decode("cp1252", errors="replace")
        )
        text = re.sub(r"[ \t]+", " ", _rtf_to_text(rtf_source))
        text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        if text.strip():
            return _bounded(text, issues), "extracted"
    _add_issue(issues, "legacy_doc_unsupported")
    return "", "unsupported"


def _extract_attachment(
    part: Any, issues: list[str], reader: AttachmentReader | None = None
) -> dict[str, Any]:
    name = _safe_filename(part)
    try:
        mime = part.get_content_type().lower()
    except Exception:
        mime = "application/octet-stream"
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    data = _part_bytes(part)
    text = ""
    status = "unsupported"

    if reader and mime == "message/rfc822" and part.is_multipart():
        # Standard RFC822 attachments are parsed as a list, not a decoded byte string.
        children = part.get_payload()
        if isinstance(children, list) and len(children) == 1:
            data = children[0].as_bytes(policy=policy.default)
    if reader and data:
        result = reader(name, mime, data)
        if result is not None:
            if result.get("status") != "extracted":
                _add_issue(issues, "attachment_partial")
            return {**result, "name": name, "mime": mime}

    if mime == "application/pdf" or extension == "pdf":
        text, status = _extract_pdf(data, issues)
    elif (
        mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or extension == "docx"
    ):
        text, status = _extract_docx(data, issues)
    elif extension == "doc" or mime == "application/msword":
        text, status = _legacy_doc(data, name, issues)
    elif mime.startswith("image/"):
        status = "needs_ocr"
        _add_issue(issues, "image_attachment_needs_ocr")
    elif mime == "text/html" or extension in {"html", "htm"}:
        source = _part_source_text(part, issues)
        text = _html_to_text(source, issues)
        status = "extracted" if text else "unreadable"
        if not text:
            _add_issue(issues, "html_attachment_empty_or_unreadable")
    elif extension in {"xlsx", "xls"} or (
        extension not in {"txt", "csv"}
        and mime
        in {
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-excel",
        }
    ):
        text, status = _extract_excel(data, issues)
    elif mime.startswith("text/") or extension == "txt":
        text = _part_text(part, issues)
        status = "extracted" if text else "unreadable"
        if not text:
            _add_issue(issues, "text_attachment_empty_or_unreadable")
    else:
        _add_issue(issues, "attachment_unsupported")

    return {"name": name, "mime": mime, "text": text, "status": status}


def _header_value(message: Any, name: str, issues: list[str]) -> str:
    try:
        value = message.get(name)
        text = str(value) if value is not None else ""
    except Exception:
        _add_issue(issues, "message_header_unreadable")
        return ""
    if len(text) > 4_000:
        _add_issue(issues, "message_header_truncated")
        text = text[:4_000]
    return text


def extract_message(raw: bytes, *, reader: AttachmentReader | None = None) -> dict[str, Any]:
    """Extract message metadata, body text, and attachment text without writing files."""
    issues: list[str] = []
    if not isinstance(raw, (bytes, bytearray)):
        _add_issue(issues, "message_input_invalid")
        return _empty_message(issues)
    message_bytes = bytes(raw)
    if len(message_bytes) > MAX_MESSAGE_BYTES:
        message_bytes = message_bytes[:MAX_MESSAGE_BYTES]
        _add_issue(issues, "message_truncated_size_limit")

    try:
        message = BytesParser(policy=policy.default).parsebytes(message_bytes)
    except Exception:
        _add_issue(issues, "message_parse_failed")
        return _empty_message(issues)

    return extract_parsed_message(message, issues=issues, reader=reader)


def _empty_message(issues: list[str]) -> dict[str, Any]:
    return {
        "subject": "",
        "sender": "",
        "date": "",
        "message_id": "",
        "body_text": "",
        "attachments": [],
        "issues": issues,
    }


def extract_parsed_message(
    message: Any,
    *,
    issues: list[str] | None = None,
    preserve_plain: bool = False,
    reader: AttachmentReader | None = None,
) -> dict[str, Any]:
    """Use a parsed message directly when the transport also needs envelope headers."""
    if issues is None:
        issues = []
    result = _empty_message(issues)
    result["subject"] = _header_value(message, "subject", issues)
    result["sender"] = _header_value(message, "from", issues)
    result["date"] = _header_value(message, "date", issues)
    result["message_id"] = _header_value(message, "message-id", issues)
    if getattr(message, "defects", None):
        _add_issue(issues, "message_parse_defect")

    try:
        candidates = _body_candidates(message, issues, preserve_plain)
        result["body_text"] = "\n\n".join(text for _, text in candidates)
        result["body_text"] = _bounded(result["body_text"], issues)
    except Exception:
        _add_issue(issues, "message_body_unreadable")

    try:
        for part in _walk_parts(message):
            item = _extract_attachment(part, issues, reader)
            if item["mime"].startswith("image/") and (
                part.get_content_disposition() == "inline"
                or (part.get_content_disposition() != "attachment" and part.get("Content-ID"))
            ):
                item["inline"] = True
            result["attachments"].append(item)
    except Exception:
        _add_issue(issues, "message_attachment_scan_incomplete")

    return result


def message_evidence(body: str, attachments: Sequence[Mapping[str, str]], issues: list[str]) -> str:
    """Build bounded analysis input with an explicit source boundary for each attachment."""
    remaining = 200_000 - len(body)
    parts = [body]
    for index, attachment in enumerate(attachments, 1):
        label = f"附件 {index} · {attachment['name']} · {attachment['status']}"
        section = f"\n\n[{label}]\n{attachment['text']}"
        if len(section) > remaining:
            parts.append(section[: max(0, remaining)])
            _add_issue(issues, "attachment_evidence_truncated")
            break
        parts.append(section)
        remaining -= len(section)
    return "".join(parts)
