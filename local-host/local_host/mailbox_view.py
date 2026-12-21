"""Session-protected read-only inventory with separate, opt-in manual actions."""

from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from mailhub.connectors.imap_inventory import (
    BodySession,
    ImapInventoryError,
    ImapMailboxReader,
)
from mailhub.mime import MAX_MESSAGE_BYTES
from local_host.attachment_parser import engine, needs_parse, parse_mail
from local_host.mailbox_actions import management_routes
from local_host.mail_index import (
    Document,
    Record,
    Source,
    cache_missing_parse,
    load_documents,
    mail_key,
    matches,
    snapshot_key,
    thread_keys,
)
from local_host.screening_store import cache_identity
from local_host.resume_screening import ScreeningError, ScreeningService, cache_key
from local_host.screening_mail import (
    _cache_raw,
    _cached_raw,
    _load_raw,
    _parsed_cache_key,
    _raw_cache_key,
    present_message,
)

PAGE_SIZE = 30
SELECTION_LIMIT = 500
_MISSING_HEADER = "邮件头未读出，点击查看原件"
_PREFIX = re.compile(
    r"(?:reply|re|forward|fwd|fw|回复|答复|转发|回覆|轉發)\s*(?:\[\d+\])?\s*(?:[:：]|[—–－]+|-\s+)\s*",
    re.IGNORECASE,
)


class ListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder: str = Field(default="", max_length=1024)
    query: str = Field(default="", max_length=160)
    page: int = Field(default=1, ge=1)
    refresh: bool = False
    group_by: Literal["time", "subject", "sender", "thread"] = "time"
    expanded: str = Field(default="", max_length=64)
    member_page: int = Field(default=1, ge=1)
    selected_only: list[Annotated[str, Field(max_length=64)]] | None = Field(
        default=None, max_length=SELECTION_LIMIT
    )


def _group_label(row: dict[str, Any], mode: str) -> str:
    if mode == "sender":
        return str(row["address"]).strip().casefold()
    if row["subject"] == _MISSING_HEADER:
        return ""
    label = " ".join(row["subject"].split())
    start = 0
    while match := _PREFIX.match(label, start):
        start = match.end()
    return label[start:]


def _page(requested: int, count: int) -> tuple[int, slice]:
    page = min(requested, max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE))
    return page, slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)


class MailboxIndex:
    """One account snapshot shared by the mailbox, workspace search and chat."""

    def __init__(self, service: ScreeningService) -> None:
        self.service = service
        self.account: Record = {}
        self.folders: list[Record] = []
        self.rows: list[Record] = []
        self.sources: dict[str, Source] = {}
        self.links: dict[str, list[str]] = {}
        self.documents: dict[str, Document] = {}
        self.task: asyncio.Task[None] | None = None
        self.builder: asyncio.Task[None] | None = None
        self.progress: Record = {}
        self.updated = 0.0
        self.failed = False
        self._downloads = asyncio.Lock()

    async def close(self) -> None:
        tasks = [t for t in (self.task, self.builder) if t and not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def ensure(self, refresh: bool = False) -> None:
        account = self.service.store.config("account") or {}
        if account != self.account:
            for task in (self.task, self.builder):
                if task and not task.done():
                    task.cancel()
            self.task = self.builder = None
            self.account = account
            self.folders, self.rows = [], []
            self.sources, self.links, self.documents, self.progress = {}, {}, {}, {}
            self.updated = 0
        if not account:
            raise HTTPException(409, detail={"code": "mailbox_not_connected"})
        if self.task and not self.task.done():
            return
        if not self.task or refresh or time.monotonic() - self.updated > 300:
            self.failed = False
            self.task = asyncio.create_task(self._scan(self.account, refresh))

    def _check(self, account: Record) -> None:
        if account != self.account or account != self.service.store.config("account"):
            raise HTTPException(409, detail={"code": "screening_account_changed"})

    def _restore(
        self, account: Record
    ) -> tuple[Record, dict[str, Document], list[str]]:
        saved = self.service.store.config(snapshot_key(account)) or {}
        docs, pending = load_documents(self.service, account, saved.get("sources", {}))
        return saved, docs, pending

    def local_matches(self, account: Record, needle: str) -> list[Record]:
        # Called in the workspace search worker. Never initiate a server read here.
        rows, docs = self.rows, self.documents
        if self.account != account or not rows:
            saved, docs, _ = self._restore(account)
            rows = saved.get("rows", [])
        return matches(rows, docs, needle)

    async def _scan(self, account: Record, refresh: bool) -> None:
        pending: list[str] = []
        try:
            if not self.updated:
                saved, docs, pending = await asyncio.to_thread(self._restore, account)
                self._check(account)
                self.rows = saved.get("rows", [])
                self.folders = saved.get("folders", [])
                self.links = saved.get("links", {})
                self.sources = {
                    k: tuple(v) for k, v in saved.get("sources", {}).items()
                }
                self.documents = docs
            reader = self.service.reader(account)
            auth = self.service.credential(account)
            folders = await asyncio.to_thread(reader.list_folders, auth)
            self._check(account)
            old = {f["ref"]: f for f in self.folders}
            self.folders = [
                dict(
                    ref=f.folder_ref,
                    name="收件箱" if f.name.upper() == "INBOX" else f.name,
                    count=old.get(f.folder_ref, {}).get("count", 0),
                    reported=old.get(f.folder_ref, {}).get("reported", 0),
                    status="loading",
                    attributes=getattr(f, "attributes", ()),
                )
                for f in folders
                if f.selectable
            ]
            limit = asyncio.Semaphore(2)
            previous: dict[str, list[Record]] = defaultdict(list)
            for row in self.rows:
                previous[row["folder"]].append(row)

            async def collect(
                folder: Record,
            ) -> tuple[list[Record], dict[str, Source], dict[str, list[str]]]:
                ref = folder["ref"]
                rows = previous[ref]
                sources = {r["id"]: self.sources[r["id"]] for r in rows}
                links = {r["id"]: self.links.get(r["id"], []) for r in rows}
                try:
                    async with limit:
                        # A count mismatch can mean a deletion, a move, or a new UID
                        # epoch. Only a fresh visible UID set can settle those cases.
                        delta = None
                        if (
                            not refresh
                            and sources
                            and all(r["subject"] != _MISSING_HEADER for r in rows)
                            and hasattr(reader, "read_new_headers")
                        ):
                            validity = next(iter(sources.values()))[1]
                            delta = await asyncio.to_thread(
                                reader.read_new_headers,
                                auth,
                                ref,
                                validity=validity,
                                registered={v[2] for v in sources.values()},
                            )
                            if (
                                delta.validity != validity
                                or delta.remaining
                                or delta.missing
                                or delta.visible != len(rows) + len(delta.headers)
                            ):
                                delta = None
                        if delta is None:
                            snap = await asyncio.to_thread(
                                reader.read_headers, auth, ref
                            )
                            validity = snap.uid_validity
                            headers, missing = snap.headers, snap.missing_uids
                            reported, complete = snap.known_total_count, snap.complete
                            rows, sources, links = [], {}, {}
                        else:
                            headers, missing = delta.headers, ()
                            reported, complete = (
                                delta.total,
                                delta.total == delta.visible,
                            )
                    self._check(account)
                    for h in headers:
                        source = (ref, validity, h.uid)
                        key = mail_key(account, source)
                        sources[key] = source
                        links[key] = [
                            getattr(h, "message_id", "") or "",
                            getattr(h, "in_reply_to", "") or "",
                            *getattr(h, "references", ()),
                        ]
                        rows.append(
                            dict(
                                id=key,
                                folder=ref,
                                subject=h.subject,
                                name=h.from_name or "",
                                address=h.from_address or "",
                                date=h.date.isoformat() if h.date else "",
                            )
                        )
                    for uid in missing:
                        source = (ref, validity, uid)
                        key = mail_key(account, source)
                        sources[key] = source
                        rows.append(
                            dict(
                                id=key,
                                folder=ref,
                                subject=_MISSING_HEADER,
                                name="",
                                address="",
                                date="",
                            )
                        )
                    evidence = (
                        self.service.store.config(
                            "coverage:" + cache_key(cache_identity(account), ref)
                        )
                        or {}
                    )
                    folder.update(
                        validity=validity,
                        historical=evidence.get("reported_total", 0),
                        count=len(rows),
                        reported=reported,
                        status="ready" if complete else "partial",
                    )
                except Exception:
                    folder["status"] = "failed"
                return rows, sources, links

            parts = await asyncio.gather(*(collect(f) for f in self.folders))
            self._check(account)
            self.sources = {k: v for _, sources, _ in parts for k, v in sources.items()}
            self.links = {k: v for _, _, links in parts for k, v in links.items()}
            self.rows = sorted(
                (r for rows, _, _ in parts for r in rows),
                key=lambda r: (r["date"], self.sources[r["id"]][2]),
                reverse=True,
            )
            self.documents = {
                k: v for k, v in self.documents.items() if k in self.sources
            }
            await asyncio.to_thread(
                self.service.store.set_config,
                snapshot_key(account),
                dict(
                    folders=self.folders,
                    rows=self.rows,
                    sources=self.sources,
                    links=self.links,
                ),
            )
            added, local = await asyncio.to_thread(
                load_documents,
                self.service,
                account,
                {
                    k: v
                    for k, v in self.sources.items()
                    if k not in self.documents or self.documents[k].outdated
                },
            )
            self._check(account)
            self.documents.update(added)
            pending.extend(local)
        except Exception:
            self.failed = True
        else:
            self.failed = False
        finally:
            if account is self.account:
                self.updated = time.monotonic()
        if pending and account is self.account and not self.building:
            # Hosted extraction remains opt-in. Repair only missing parses there,
            # leaving older (possibly richer) results and manual upgrades intact.
            remote = engine() == "service"
            ids = [
                k
                for k in dict.fromkeys(pending)
                if k in self.sources and (not remote or k not in self.documents)
            ]
            if ids:
                self._start(ids, local=True)

    @property
    def building(self) -> bool:
        return bool(self.builder and not self.builder.done())

    def _start(self, ids: list[str], *, local: bool) -> None:
        self.progress = dict(
            total=len(ids), done=0, errors=0, cancelled=False, local=local
        )
        self.builder = asyncio.create_task(
            self._build(self.account, ids, local, self.progress)
        )

    async def control(self, action: str) -> Record:
        self.ensure()
        if action == "cancel":
            if self.builder and self.building:
                self.progress["cancelled"] = True
                self.builder.cancel()
                await asyncio.gather(self.builder, return_exceptions=True)
        elif not self.building:
            if self.task and not self.task.done():
                raise HTTPException(409, detail={"code": "mailbox_refreshing"})
            self._start(
                [
                    k
                    for k in self.sources
                    if k not in self.documents or self.documents[k].outdated
                ],
                local=False,
            )
        return self.status()

    def status(self) -> Record:
        return dict(
            **self.progress,
            running=self.building,
            indexed=len(self.documents),
            remote=engine() == "service",
            outdated=sum(d.outdated for d in self.documents.values()),
            files=sum(len(doc.files) for doc in self.documents.values()),
            inline=sum(doc.inline for doc in self.documents.values()),
            partial=sum(doc.partial for doc in self.documents.values()),
        )

    async def parse_and_cache(
        self,
        account: Record,
        key: str,
        raw: bytes,
        *,
        raw_cached: bool = False,
        local_only: bool = False,
    ) -> Record:
        """Index a resolved original, including one read by a selected-mail batch."""
        self._check(account)
        source = self.sources.get(key)
        if not source:
            raise HTTPException(404, detail={"code": "screening_message_not_found"})
        if not raw or len(raw) > MAX_MESSAGE_BYTES:
            raise ScreeningError("screening_mail_unavailable")
        identity = cache_identity(account)
        try:
            if not raw_cached:
                raw_key = _raw_cache_key(identity, *source)
                await asyncio.to_thread(_cache_raw, self.service, raw_key, raw)
            parsed_key = _parsed_cache_key(identity, *source)
            parsed = await asyncio.to_thread(self.service.store.cached, parsed_key)
            if parsed is None or (not local_only and needs_parse(self.service, parsed)):
                self._check(account)
                parsed = await asyncio.to_thread(
                    parse_mail, self.service, raw, identity, local_only=local_only
                )
                self._check(account)
                if self.sources.get(key) != source:
                    raise HTTPException(
                        404, detail={"code": "screening_message_not_found"}
                    )
                if local_only:
                    parsed = await asyncio.to_thread(
                        cache_missing_parse, self.service, account, parsed_key, parsed
                    )
                else:
                    await asyncio.to_thread(
                        self.service.store.cache, parsed_key, parsed
                    )
            assert parsed is not None
            doc = await asyncio.to_thread(Document.from_message, self.service, parsed)
        except HTTPException:
            raise
        except Exception:
            raise ScreeningError("screening_mail_unavailable") from None
        self._check(account)
        if self.sources.get(key) != source:
            raise HTTPException(404, detail={"code": "screening_message_not_found"})
        self.documents[key] = doc
        return parsed

    async def _batch(
        self,
        account: Record,
        folder: str,
        validity: str,
        batch: dict[int, str],
        local: bool,
        session: BodySession | None = None,
    ) -> dict[str, bytes]:
        identity = cache_identity(account)
        bodies: dict[str, bytes] = {}
        wanted = []
        async with self._downloads:
            self._check(account)
            for uid, key in batch.items():
                if key not in self.sources:
                    continue
                raw = await asyncio.to_thread(
                    _cached_raw,
                    self.service,
                    _raw_cache_key(identity, folder, validity, uid),
                )
                if raw:
                    bodies[key] = raw
                elif not local:
                    wanted.append(uid)
            if wanted:
                self._check(account)
                try:
                    if session is not None:
                        fetched = await asyncio.to_thread(
                            session.fetch, folder, validity, wanted
                        )
                    else:
                        fetched = await asyncio.to_thread(
                            self.service.reader(account).fetch_many_by_uid,
                            self.service.credential(account),
                            folder,
                            validity,
                            wanted,
                        )
                except ImapInventoryError as exc:
                    if exc.code in ("imap_provider_unavailable", "imap_auth_failed"):
                        raise
                    return bodies
                self._check(account)
                for body in fetched:
                    raw = body.raw_message
                    if (
                        body.uid in wanted
                        and raw
                        and not body.error_code
                        and len(raw) <= MAX_MESSAGE_BYTES
                    ):
                        await asyncio.to_thread(
                            _cache_raw,
                            self.service,
                            _raw_cache_key(identity, folder, validity, body.uid),
                            raw,
                        )
                        bodies[batch[body.uid]] = raw
        return bodies

    async def _build(
        self, account: Record, ids: list[str], local: bool, progress: Record
    ) -> None:
        by_folder: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        for key in ids:
            if source := self.sources.get(key):
                folder, validity, uid = source
                by_folder[folder, validity].append((uid, key))
        session = None
        try:
            if not local:
                reader = self.service.reader(account)
                if isinstance(reader, ImapMailboxReader):
                    session = BodySession(reader, self.service.credential(account))
            for (folder, validity), members in by_folder.items():
                members.sort(reverse=True)
                for start in range(0, len(members), 6):
                    batch = dict(members[start : start + 6])
                    bodies = await self._batch(
                        account, folder, validity, batch, local, session
                    )
                    for key in batch.values():
                        self._check(account)
                        try:
                            if key in bodies:
                                await self.parse_and_cache(
                                    account,
                                    key,
                                    bodies[key],
                                    raw_cached=True,
                                    local_only=local and engine() == "service",
                                )
                            else:
                                progress["errors"] += 1
                        except Exception:
                            progress["errors"] += 1
                        progress["done"] += 1
                    del bodies
        except Exception:
            progress["errors"] += progress["total"] - progress["done"]
        finally:
            if session is not None:
                await asyncio.to_thread(session.close)

    def listing(self, query: ListQuery) -> Record:
        self.ensure(query.refresh)
        return self._listing(query)

    def _listing(self, query: ListQuery, matched: list[Record] | None = None) -> Record:
        needle = query.query.casefold().strip()
        rows = self.rows if matched is None else matched
        if query.selected_only is not None:
            ids = set(query.selected_only)
            rows = [r for r in rows if r["id"] in ids]
        if query.folder:
            rows = [r for r in rows if r["folder"] == query.folder]
        if needle and matched is None:
            rows = matches(rows, self.documents, needle)
        groups = []
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        if query.group_by != "time":
            threads = thread_keys(self.links) if query.group_by == "thread" else {}
            for row in rows:
                label = _group_label(row, query.group_by)
                # Unidentified senders and empty subjects are unrelated by default.
                key = (label.casefold(), "" if label else row["id"])
                if query.group_by == "thread":
                    key = ("thread", threads.get(row["id"], row["id"]))
                buckets.setdefault(key, []).append(row)
            page, window = _page(query.page, len(buckets))
            for key, members in list(buckets.items())[window]:
                ref = cache_key(query.group_by, key)
                expanded = ref == query.expanded
                member_page, segment = _page(query.member_page, len(members))
                groups.append(
                    dict(
                        ref=ref,
                        label=_group_label(members[0], query.group_by),
                        latest=members[0],
                        count=len(members),
                        ids=[r["id"] for r in members]
                        if len(members) <= SELECTION_LIMIT
                        else [],
                        items=members[segment] if expanded else [],
                        member_page=member_page if expanded else 1,
                    )
                )
        else:
            page, window = _page(query.page, len(rows))
        return dict(
            folders=self.folders,
            index=self.status(),
            loading=bool(self.task and not self.task.done()),
            failed=self.failed,
            total=len(self.rows),
            matched=len(rows),
            page=page,
            page_size=PAGE_SIZE,
            items=rows[window] if query.group_by == "time" else [],
            groups=groups,
            group_count=len(buckets),
        )

    async def _read(self, key: str) -> tuple[bytes, Record]:
        self.ensure()
        account = self.account
        if key not in self.sources and self.task:
            await asyncio.shield(self.task)
        source = self.sources.get(key)
        if not source or account != self.service.store.config("account"):
            raise HTTPException(404, detail={"code": "screening_message_not_found"})
        try:
            async with self._downloads:
                self._check(account)
                raw = await _load_raw(self.service, account, *source)
            parsed = await self.parse_and_cache(account, key, raw, raw_cached=True)
        except ScreeningError as exc:
            raise HTTPException(
                404 if exc.code == "screening_message_not_found" else 503,
                detail={"code": exc.code},
            ) from None
        if account != self.service.store.config("account"):
            raise HTTPException(409, detail={"code": "screening_account_changed"})
        return raw, parsed

    async def original(self, key: str) -> bytes:
        raw, _ = await self._read(key)
        return raw

    async def message(self, key: str) -> Record:
        raw, parsed = await self._read(key)
        account = self.account
        result = await present_message(raw, parsed)
        self._check(account)
        return result


def mailbox_routes(index: MailboxIndex) -> APIRouter:
    router = APIRouter(prefix="/mailbox")
    router.include_router(management_routes(index))

    @router.post("/list")
    async def listing(query: ListQuery) -> dict[str, Any]:
        if not query.query.strip():
            return index.listing(query)
        index.ensure(query.refresh)
        account = index.account
        matched = await asyncio.to_thread(
            matches, index.rows, index.documents, query.query.strip().casefold()
        )
        index._check(account)
        return index._listing(query, [r for r in matched if r["id"] in index.sources])

    @router.post("/index/{action}")
    async def control(action: Literal["start", "cancel"]) -> Record:
        return await index.control(action)

    @router.get("/messages/{key}")
    async def message(key: str) -> dict[str, Any]:
        return await index.message(key)

    @router.get("/messages/{key}/raw")
    async def download(key: str) -> Response:
        return Response(
            await index.original(key),
            media_type="message/rfc822",
            headers={
                "Content-Disposition": 'attachment; filename="mailhub-message.eml"',
                "Cache-Control": "no-store",
            },
        )

    return router
