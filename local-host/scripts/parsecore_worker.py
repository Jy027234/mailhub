"""One attachment per isolated Python process. Only the JSON reply leaves stdout."""

import io
import json
import os
import sys
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

MAX_BYTES = 25 * 1024 * 1024
MAX_CHARS = 50_000
IMAGES = {".png", ".jpg", ".jpeg", ".gif"}
SHEETS = {".xls", ".xlsx", ".xlsm"}
EMPTY = {
    "text": "",
    "status": "unreadable",
    "pages": 0,
    "tables": 0,
    "engine": "parsecore",
}


def prepare_image(data: bytes, path: Path) -> tuple[bool, bool]:
    from PIL import Image, ImageOps

    # Normalize palette GIFs and transparency before OCR. A transparent signature
    # may contain arbitrary hidden RGB values, even on an entirely blank canvas.
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF")) as source:
        if source.width * source.height > 32_000_000:
            raise ValueError("image too large")
        animated = getattr(source, "is_animated", False)
        frame = ImageOps.exif_transpose(source).convert("RGBA")
        canvas = Image.new("RGB", frame.size, "white")
        canvas.paste(frame, mask=frame.getchannel("A"))
        low, high = canvas.convert("L").getextrema()
        if low == high:
            return False, animated
        canvas.save(path, format="PNG")
        return True, animated


def parse(data: bytes, suffix: str) -> dict:
    from parsecore import BlockType, ParseRequest
    from parsecore.config import OcrProviderSettings
    from parsecore.parsers import DocxParser, ExcelParser, ImageOcrParser, PdfTextParser

    # Call SDK adapters directly. No stores, indexing, remote services, or shared OCR cache.
    ocr = OcrProviderSettings(
        enabled=True,
        provider="rapidocr",
        options={"det_limit_type": "max", "det_limit_side_len": 1600},
    )
    partial = False
    path = Path("attachment.png" if suffix in IMAGES else "attachment" + suffix)
    if suffix in IMAGES:
        parser = ImageOcrParser(
            media_types=(), extensions=(".png",), ocr_provider_settings=ocr
        )
        has_content, partial = prepare_image(data, path)
        if not has_content:
            return {**EMPTY, "pages": 1, "engine": f"parsecore/{parser.name}"}
    else:
        path.write_bytes(data)
        if suffix in SHEETS:
            parser = ExcelParser(media_types=(), extensions=(suffix,))
        elif suffix == ".docx":
            parser = DocxParser(media_types=(), extensions=(suffix,))
        else:
            parser = PdfTextParser(
                media_types=(),
                extensions=(suffix,),
                ocr_provider_settings=ocr,
                options={
                    "post_process": {
                        "dual_channel": True,
                        "ocr_bad_pages": True,
                        "ocr_cache": False,
                        "merge_cross_page_paragraphs": False,
                    }
                },
            )
    blocks = parser.parse(
        ParseRequest(doc_id="attachment", file_path=str(path.resolve()))
    )
    lines = []
    pages = tables = 0
    previous = None
    for block in blocks:
        # The first title is always the temporary filename, never attachment text.
        if block.block_id == "attachment-title":
            continue
        meta = block.metadata
        page = meta.get("logical_page") or meta.get("page") or 1
        pages = max(pages, page)
        if (
            meta.get("truncated")
            or meta.get("ocr_error_reason")
            or meta.get("ocr_region_failures")
        ):
            partial = True
        if meta.get("index_policy") == "skip" or block.type == BlockType.IMAGE:
            continue
        content = block.content.replace("\x00", "").strip()
        if not content:
            continue
        if page != previous:
            sheet = meta.get("sheet_name")
            lines.append(f"[工作表 {page} · {sheet}]" if sheet else f"[第 {page} 页]")
            previous = page
        if block.type == BlockType.TABLE:
            tables += 1
            if meta.get("table_title"):
                lines.append(meta["table_title"])
        lines.append(content)
    text = "\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
        partial = True
    return {
        "text": text,
        "status": "unreadable" if not text else "partial" if partial else "extracted",
        "pages": pages,
        "tables": tables,
        "engine": f"parsecore/{parser.name}",
    }


def main() -> dict:
    suffix = sys.argv[1].lower() if len(sys.argv) == 2 else ""
    if suffix not in IMAGES | SHEETS | {".pdf", ".docx"}:
        return EMPTY
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        return EMPTY
    with TemporaryDirectory(prefix="parsecore-") as folder, chdir(folder):
        return parse(data, suffix)


if __name__ == "__main__":
    # Native libraries may print document fragments or diagnostics directly to a file descriptor.
    with (
        os.fdopen(os.dup(sys.stdout.fileno()), "wb") as reply,
        open(os.devnull, "wb") as sink,
    ):
        os.dup2(sink.fileno(), sys.stdout.fileno())
        os.dup2(sink.fileno(), sys.stderr.fileno())
        try:
            result = main()
        except Exception:
            result = EMPTY
        reply.write(
            json.dumps(result, ensure_ascii=False).encode("utf-8", errors="replace")
        )
