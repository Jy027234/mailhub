"""Account-scoped extraction. The local worker receives only the attachment bytes."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4
import zipfile
import zlib
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import httpx

from mailhub.mime import (
    MAX_MESSAGE_BYTES,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_EXPANDED_BYTES,
    message_evidence,
    extract_parsed_message,
)
from local_host.screening_store import cache_identity

if TYPE_CHECKING:
    from local_host.resume_screening import ScreeningService

VERSION = "7f8a83c"
ROOT = Path(__file__).resolve().parents[1]
PYTHON = (
    ROOT
    / "data"
    / "runtime"
    / ("parsecore-" + VERSION)
    / "venv"
    / "Scripts"
    / "python.exe"
)
WORKER = ROOT / "scripts" / "parsecore_worker.py"
EXTENSIONS = {
    ".pdf",
    ".docx",
    ".xls",
    ".xlsx",
    ".xlsm",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
}
_LIMIT = threading.BoundedSemaphore(2)
_LOCKS = [threading.Lock() for _ in range(32)]


def has_local_socket() -> bool:
    return bool(os.getenv("MAILHUB_PARSECORE_SOCKET"))


def engine() -> str:
    if os.getenv("MAILHUB_PARSECORE_URL") or os.getenv("MAILHUB_PARSECORE_SOCKET"):
        return "service"
    if os.getenv("MAILHUB_PARSECORE_PYTHON"):
        return "local"
    return "basic"


def version() -> str:
    target = (
        os.getenv("MAILHUB_PARSECORE_SOCKET")
        or os.getenv("MAILHUB_PARSECORE_URL")
        or ""
    )
    return f"{engine()}-{VERSION}-2-" + hashlib.sha256(target.encode()).hexdigest()[:12]


def needs_parse(service: ScreeningService, parsed: Any) -> bool:
    if not isinstance(parsed, dict):
        return True
    if not parsed.get("attachments"):
        return False
    if parsed.get("parser_retry_after", 0):
        return bool(time.time() >= parsed["parser_retry_after"])
    if not parsed.get("inline_classified") and any(
        isinstance(a, dict) and str(a.get("mime", "")).startswith("image/")
        for a in parsed["attachments"]
    ):
        return True
    if engine() != "basic":
        return bool(parsed.get("parser_version") != version())
    return any(
        a.get("status") == "unsupported"
        and str(a.get("name", "")).lower().endswith((".xls", ".xlsx", ".zip", ".eml"))
        and parsed.get("parser_version") != version()
        for a in parsed["attachments"]
        if isinstance(a, dict)
    )


def _local(suffix: str, data: bytes) -> dict[str, Any]:
    # Never pass mailbox, gateway or other host credentials to a parser.
    env = {
        k: os.environ[k]
        for k in (
            "SystemRoot",
            "SYSTEMROOT",
            "WINDIR",
            "PATH",
            "LANG",
            "USERPROFILE",
            "LOCALAPPDATA",
            "HOME",
        )
        if k in os.environ
    }
    temp = ROOT / "data" / "runtime" / "scratch"
    temp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp) as folder:
        env.update(TEMP=folder, TMP=folder, TMPDIR=folder)
        result = subprocess.run(
            [os.environ["MAILHUB_PARSECORE_PYTHON"], "-I", str(WORKER), suffix],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=True,
            env=env,
            cwd=folder,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return json.loads(result.stdout.decode("utf-8"))


def _remote(suffix: str, data: bytes) -> dict[str, Any]:
    socket = os.getenv("MAILHUB_PARSECORE_SOCKET")
    if socket:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=socket), timeout=100, trust_env=False
        ) as client:
            return (
                client.post("http://parser/parse/" + suffix, content=data)
                .raise_for_status()
                .json()
            )
    # External deployments are opt-in. Never retry an upload on a different host.
    url = os.environ["MAILHUB_PARSECORE_URL"].rstrip("/")
    parsed = urlsplit(url)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            )
        )
    ):
        raise ValueError("invalid_parse_service")
    token = os.getenv("MAILHUB_PARSECORE_API_KEY", "")
    headers = {"x-api-key": token} if token else {}
    doc = "mail-" + uuid4().hex
    mime = mimetypes.guess_type("file" + suffix)[0] or "application/octet-stream"
    with httpx.Client(
        base_url=url + "/v1/parse/",
        headers=headers,
        trust_env=False,
        timeout=35,
        follow_redirects=False,
    ) as client:
        uploaded = (
            client.post(
                "uploads",
                files={"file": ("file" + suffix, data, mime)},
                data={"doc_id": doc, "profile": "auto"},
            )
            .raise_for_status()
            .json()
        )
        job = (
            client.post(
                "jobs",
                json={
                    "doc_id": doc,
                    "file_path": uploaded["parsecore_server_file_path"],
                    "media_type": mime,
                    "options": {"profile": "auto"},
                },
            )
            .raise_for_status()
            .json()
        )
        jid = job["job_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,180}", jid):
            raise ValueError("invalid_job")
        deadline = time.monotonic() + 90
        while job.get("state") not in ("done", "failed", "partial", "cancelled"):
            if time.monotonic() > deadline:
                client.post(f"jobs/{jid}/cancel")
                raise TimeoutError
            time.sleep(0.7)
            job = client.get("jobs/" + jid).raise_for_status().json()
        if job["state"] != "done":
            raise ValueError("parse_failed")
        response = (
            client.get("documents/" + doc, params={"projection": "full"})
            .raise_for_status()
            .json()
        )
        if (
            response.get("doc_id") != doc
            or (response.get("job") or {}).get("job_id") != jid
        ):
            raise ValueError("unpublished_result")
        blocks = response["blocks"]
        text = "\n".join(str(b["content"]) for b in blocks if b.get("type") != "title")
        return dict(
            text=text,
            status="partial" if response.get("quality_signals") else "extracted",
            pages=len(response.get("pages", [])),
            tables=len(response.get("tables", [])),
            engine="service",
        )


def _validate(suffix: str, data: bytes) -> bool:
    if len(data) > MAX_MESSAGE_BYTES:
        return False
    if suffix not in {".docx", ".xlsx", ".xlsm"}:
        return True
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries = z.infolist()
            return (
                len(entries) <= MAX_ZIP_ENTRIES
                and sum(x.file_size for x in entries) <= MAX_ZIP_EXPANDED_BYTES
                and not any(x.flag_bits & 1 for x in entries)
            )
    except (OSError, ValueError, zipfile.BadZipFile):
        return False


def _bundle(name: str, mime: str, data: bytes, reader: Any) -> dict[str, Any]:
    """Open one container level in memory. Nested containers stay opaque."""
    skipped = False
    if mime == "message/rfc822" or name.lower().endswith(".eml"):
        message = BytesParser(policy=policy.default).parsebytes(data)
    else:
        message = EmailMessage()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = [entry for entry in archive.infolist() if not entry.is_dir()]
            if (
                len(files) > MAX_ZIP_ENTRIES
                or sum(f.file_size for f in files) > MAX_ZIP_EXPANDED_BYTES
            ):
                raise ValueError("oversized_archive")
            total = 0
            for i, entry in enumerate(files):
                if i >= 12:
                    skipped = True
                    break
                filename = re.split(r"[\\/]", entry.filename)[-1]
                suffix = Path(filename).suffix.lower()
                total += entry.file_size
                if (
                    suffix not in EXTENSIONS | {".txt", ".csv", ".md", ".html"}
                    or entry.flag_bits & 1
                    or total > MAX_MESSAGE_BYTES
                    or entry.compress_type
                    not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                ):
                    skipped = True
                    continue
                content_type = (
                    "text"
                    if suffix in {".txt", ".csv", ".md", ".html"}
                    else "application"
                )
                message.add_attachment(
                    archive.read(entry),
                    maintype=content_type,
                    subtype="plain" if content_type == "text" else "octet-stream",
                    filename=filename,
                )
        if not message.is_multipart():
            return dict(text="", status="unsupported")
    parsed = extract_parsed_message(message, reader=reader)
    files_read = parsed["attachments"]
    text = message_evidence(parsed["body_text"], files_read, parsed["issues"])
    partial = bool(skipped or parsed["issues"] or len(text) > 50000)
    return dict(
        text=text[:50000], status="partial" if partial or not text else "extracted"
    )


def parse_mail(
    service: ScreeningService,
    raw: bytes,
    scope: str = "",
    *,
    message: Any = None,
    local_only: bool = False,
) -> dict[str, Any]:
    """With local_only, use only built-in extraction and scoped cached results."""
    if not scope:
        account = service.store.config("account") or {}
        scope = cache_identity(account) if account else "unconnected"
    failures = 0
    deferred = False
    mode = engine()
    tag = version()
    started = time.monotonic()

    def read(name: str, mime: str, data: bytes) -> dict[str, Any] | None:
        nonlocal failures, deferred
        suffix = Path(name).suffix.lower()
        if suffix not in EXTENSIONS:
            suffix = mimetypes.guess_extension(mime) or ""
        if suffix not in EXTENSIONS:
            return None
        if not _validate(suffix, data):
            return dict(text="", status="unreadable", engine="blocked")
        key = hashlib.sha256(f"{tag}:{scope}:{suffix}:".encode() + data).hexdigest()
        if local_only:
            cached = service.store.cached(key)
            if not cached:
                deferred = True
            return cached or None
        try:
            with _LOCKS[int(key[:2], 16) % len(_LOCKS)]:
                cached = service.store.cached(key)
                if cached:
                    return cached
                if failures >= 2 or time.monotonic() - started > 110:
                    raise TimeoutError
                with _LIMIT:
                    result = (_remote if mode == "service" else _local)(suffix, data)
                text = result["text"].strip()
                status = result["status"]
                if status not in {"partial", "unreadable", "extracted"}:
                    raise ValueError
                if not text or status == "unreadable":
                    # Let the native reader try a non-image document.
                    if suffix not in {".png", ".jpg", ".jpeg", ".gif"}:
                        raise ValueError
                    text, status = "", "unreadable"
                value = dict(
                    text=text[:50000],
                    status="partial" if len(text) > 50000 else status,
                    engine="parsecore",
                    pages=int(result.get("pages", 0)),
                    tables=int(result.get("tables", 0)),
                )
                service.store.cache(key, value)
                return value
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            httpx.HTTPError,
        ):
            failures += 1
            return None

    def read_file(name: str, mime: str, data: bytes) -> dict[str, Any] | None:
        leaf = read if mode != "basic" else None
        if mime in {"message/rfc822", "application/zip"} or name.lower().endswith(
            (".eml", ".zip")
        ):
            try:
                return _bundle(name, mime, data, leaf)
            except (
                OSError,
                RuntimeError,
                ValueError,
                zipfile.BadZipFile,
                zlib.error,
                EOFError,
            ):
                return dict(text="", status="unreadable")
        return leaf(name, mime, data) if leaf else None

    if message is None:
        message = BytesParser(policy=policy.default).parsebytes(raw[:MAX_MESSAGE_BYTES])
    result = extract_parsed_message(message, reader=read_file)
    for field in ("to", "cc"):
        result[field] = str(message.get(field, ""))[:2000]
    if len(raw) > MAX_MESSAGE_BYTES:
        result["issues"].append("message_truncated_size_limit")
    if failures:
        result["issues"].append("parsecore_fallback")
        result["parser_retry_after"] = int(time.time()) + 300
    if deferred:
        result["issues"].append("parsecore_deferred")
    result["parser_version"] = "local-only" if deferred else tag
    result["inline_classified"] = True
    return result
