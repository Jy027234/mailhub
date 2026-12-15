"""Compatibility imports for the shared, read-only mail extractor."""

from mailhub.mime import (
    MAX_DOCX_XML_BYTES,
    MAX_MESSAGE_BYTES,
    MAX_PDF_PAGES,
    MAX_SOURCE_CHARS,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_EXPANDED_BYTES,
    extract_message,
)

__all__ = [
    "MAX_DOCX_XML_BYTES",
    "MAX_MESSAGE_BYTES",
    "MAX_PDF_PAGES",
    "MAX_SOURCE_CHARS",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_EXPANDED_BYTES",
    "extract_message",
]
