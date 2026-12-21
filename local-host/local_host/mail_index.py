"""Local mailbox search. Only the existing encrypted store persists mail text."""

from __future__ import annotations

import re
import time
import zlib
from dataclasses import dataclass
from typing import Any

from local_host.attachment_parser import needs_parse
from local_host.resume_screening import ScreeningService, cache_key
from local_host.screening_mail import _parsed_cache_key, _raw_cache_key
from local_host.screening_store import cache_identity, mailbox_scope

Source = tuple[str, str, int]
Record = dict[str, Any]


def snapshot_key(account: Record) -> str:
    return "mailbox-index:" + cache_key(
        mailbox_scope(account),
        account.get("workspace_ref") or account["credential_ref"],
    )


def mail_key(account: Record, source: Source) -> str:
    return cache_key(
        "mailbox", account.get("workspace_ref") or account["credential_ref"], *source
    )


def thread_keys(links: dict[str, list[str]]) -> dict[str, str]:
    """Join chains across folders using explicit RFC 5322 links only."""
    parents: dict[str, str] = {}

    def root(key: str) -> str:
        while key in parents:
            parent = parents[key]
            parents[key] = parents.get(parent, parent)
            key = parent
        return key

    for key, fields in links.items():
        for identifier in re.findall(r"<[^<>\s]{1,255}>", " ".join(fields)):
            left, right = root(key), root(identifier)
            if left != right:
                parents[max(left, right)] = min(left, right)
    return {key: root(key) for key in links}


def _pack(text: str) -> bytes:
    # Keep the hot search copy compact even with long documents and CJK text.
    return zlib.compress(text.casefold().encode(), level=1) if text else b""


@dataclass(frozen=True, slots=True)
class Document:
    body: bytes
    contacts: bytes
    files: tuple[tuple[str, bytes], ...]
    partial: int
    needs_refresh: bool
    inline: int = 0
    retry_after: float = 0

    @property
    def outdated(self) -> bool:
        return self.needs_refresh or bool(
            self.retry_after and time.time() >= self.retry_after
        )

    @classmethod
    def from_message(cls, service: ScreeningService, parsed: Record) -> Document:
        files = parsed.get("attachments", [])
        return cls(
            _pack(parsed["body_text"]),
            _pack(" ".join(str(parsed.get(k) or "") for k in ("sender", "to", "cc"))),
            tuple((a.get("name") or "附件", _pack(a.get("text") or "")) for a in files),
            sum(a.get("status") not in {"ok", "extracted"} for a in files),
            needs_parse(service, parsed),
            sum(bool(a.get("inline")) for a in files),
            parsed.get("parser_retry_after") or 0,
        )

    def match(self, needle: str) -> str:
        encoded = needle.encode()
        for name, text in self.files:
            if needle in name.casefold() or (text and encoded in zlib.decompress(text)):
                return "附件 · " + name
        if self.contacts and encoded in zlib.decompress(self.contacts):
            return "联系人"
        if self.body and encoded in zlib.decompress(self.body):
            return "正文"
        return ""


def query_terms(query: str) -> tuple[str, ...]:
    """Split independent conditions, preserving punctuation inside identifiers."""
    text = re.sub(
        r"(?<=[a-z0-9])(?=[一-鿿])|(?<=[一-鿿])(?=[a-z0-9])", " ", query.casefold()
    )
    words = re.split(r"[\s·、，,；;（）()]+", text)
    terms = [
        word.removesuffix("项目") if len(words) > 1 else word for word in words if word
    ]
    return tuple(dict.fromkeys(filter(None, terms))) or (query.casefold(),)


def matches(
    rows: list[Record], documents: dict[str, Document], needle: str
) -> list[Record]:
    found = []
    terms = query_terms(needle)
    if len(terms) > 12:
        terms = (needle,)
    for row in rows:
        header = [row[k].casefold() for k in ("subject", "name", "address")]
        header.append((row.get("date") or "")[:10])
        doc = documents.get(row["id"])
        labels = []
        for term in terms:
            if any(term in value for value in header):
                continue
            label = doc.match(term) if doc else ""
            if not label:
                break
            if label not in labels:
                labels.append(label)
        else:
            found.append(dict(row, match="、".join(labels)) if labels else row)
    return found


def load_documents(
    service: ScreeningService, account: Record, sources: dict[str, Source]
) -> tuple[dict[str, Document], list[str]]:
    """Read cached parses in chunks. Queue raw-only messages for local extraction."""
    docs: dict[str, Document] = {}
    raw_only: list[str] = []
    identity = cache_identity(account)
    store = service.store
    keys = list(sources)
    with store.connect() as db:
        for start in range(0, len(keys), 400):
            batch = keys[start : start + 400]
            parsed = {_parsed_cache_key(identity, *sources[k]): k for k in batch}
            raw = {_raw_cache_key(identity, *sources[k]): k for k in batch}
            marks = ",".join("?" for _ in batch)
            for ref, payload in db.execute(
                f"SELECT cache_key,payload FROM screening_message_cache WHERE cache_key IN ({marks})",
                tuple(parsed),
            ):
                docs[parsed[ref]] = Document.from_message(
                    service, store.decode(payload)
                )
            for (ref,) in db.execute(
                f"SELECT cache_key FROM screening_message_cache WHERE cache_key IN ({marks})",
                tuple(raw),
            ):
                if raw[ref] not in docs or docs[raw[ref]].outdated:
                    raw_only.append(raw[ref])
    return docs, raw_only


def cache_missing_parse(
    service: ScreeningService, account: Record, key: str, parsed: Record
) -> Record:
    """A background repair must not replace a concurrent full extraction."""
    store = service.store
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT payload FROM screening_config WHERE key='account'"
        ).fetchone()
        if not row or store.decode(row[0]) != account:
            raise PermissionError("screening_account_changed")
        added = db.execute(
            "INSERT OR IGNORE INTO screening_message_cache VALUES (?,?)",
            (key, store.encode(parsed)),
        )
        if added.rowcount:
            return parsed
        return store.decode(
            db.execute(
                "SELECT payload FROM screening_message_cache WHERE cache_key=?", (key,)
            ).fetchone()[0]
        )
