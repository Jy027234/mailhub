"""Read-only, session-protected view of every selectable IMAP folder."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from local_host.resume_screening import ScreeningError, ScreeningService, cache_key
from local_host.screening_mail import _load_raw, present_message

PAGE_SIZE = 30
SELECTION_LIMIT = 500
_MISSING_HEADER = "邮件头未读出，点击查看原件"
_PREFIX = re.compile(
    r"(?:re|fw|fwd|回复|答复|转发|回覆|轉發)\s*(?:\[\d+\])?\s*[:：]\s*",
    re.IGNORECASE,
)


class ListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder: str = Field(default="", max_length=1024)
    query: str = Field(default="", max_length=160)
    page: int = Field(default=1, ge=1)
    refresh: bool = False
    group_by: Literal["time", "subject", "sender"] = "time"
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
    """In-memory headers only. A single refresh is shared by all tabs."""

    def __init__(self, service: ScreeningService) -> None:
        self.service = service
        self.account: dict[str, Any] = {}
        self.folders: list[dict[str, Any]] = []
        self.rows: list[dict[str, Any]] = []
        self.sources: dict[str, tuple[str, str, int]] = {}
        self.task: asyncio.Task[None] | None = None
        self.updated = 0.0
        self.failed = False

    def ensure(self, refresh: bool = False) -> None:
        account = self.service.store.config("account") or {}
        if account != self.account:
            if self.task and not self.task.done():
                self.task.cancel()
            self.task = None
            self.account = account
            self.folders = []
            self.rows = []
            self.sources = {}
        if not account:
            raise HTTPException(409, detail={"code": "mailbox_not_connected"})
        if self.task and not self.task.done():
            return
        if not self.task or refresh or time.monotonic() - self.updated > 300:
            self.failed = False
            self.task = asyncio.create_task(self._scan(account))

    async def _scan(self, account: dict[str, Any]) -> None:
        try:
            reader = self.service.reader(account)
            auth = self.service.credential(account)
            folders = await asyncio.to_thread(reader.list_folders, auth)
            self.folders = [
                dict(
                    ref=f.folder_ref,
                    name="收件箱" if f.name.upper() == "INBOX" else f.name,
                    count=0,
                    reported=0,
                    status="loading",
                )
                for f in folders
                if f.selectable
            ]
            self.rows = []
            self.sources = {}
            limit = asyncio.Semaphore(2)

            async def collect(folder: dict[str, Any]) -> None:
                ref = folder["ref"]
                try:
                    async with limit:
                        snap = await asyncio.to_thread(reader.read_headers, auth, ref)
                    if account != self.account:
                        return
                    validity = snap.uid_validity
                    for header in snap.headers:
                        key = cache_key(
                            "mailbox",
                            account["credential_ref"],
                            ref,
                            validity,
                            header.uid,
                        )
                        self.sources[key] = (ref, validity, header.uid)
                        self.rows.append(
                            dict(
                                id=key,
                                folder=ref,
                                subject=header.subject,
                                name=header.from_name or "",
                                address=header.from_address or "",
                                date=header.date.isoformat() if header.date else "",
                            )
                        )
                    # A visible UID is still readable when the header could not be decoded.
                    for uid in snap.missing_uids:
                        key = cache_key(
                            "mailbox", account["credential_ref"], ref, validity, uid
                        )
                        self.sources[key] = (ref, validity, uid)
                        self.rows.append(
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
                            "coverage:" + cache_key(account["email_address"], ref)
                        )
                        or {}
                    )
                    folder.update(
                        historical=evidence.get("reported_total", 0),
                        count=len(snap.headers) + len(snap.missing_uids),
                        reported=snap.known_total_count,
                        status="ready" if snap.complete else "partial",
                    )
                    self.rows.sort(
                        key=lambda row: (row["date"], self.sources[row["id"]][2]),
                        reverse=True,
                    )
                except Exception:
                    folder["status"] = "failed"

            await asyncio.gather(*(collect(f) for f in self.folders))
        except Exception:
            self.failed = True
        finally:
            if account == self.account:
                self.updated = time.monotonic()

    def listing(self, query: ListQuery) -> dict[str, Any]:
        self.ensure(query.refresh)
        needle = query.query.casefold().strip()
        rows = self.rows
        if query.selected_only is not None:
            ids = set(query.selected_only)
            rows = [r for r in rows if r["id"] in ids]
        if query.folder:
            rows = [r for r in rows if r["folder"] == query.folder]
        if needle:
            rows = [
                r
                for r in rows
                if any(
                    needle in r[k].casefold() for k in ("subject", "name", "address")
                )
            ]
        groups = []
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        if query.group_by != "time":
            for row in rows:
                label = _group_label(row, query.group_by)
                # Unidentified senders and empty subjects are unrelated by default.
                key = (label.casefold(), "" if label else row["id"])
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

    async def original(self, key: str) -> bytes:
        self.ensure()
        account = self.account
        if key not in self.sources and self.task:
            await asyncio.shield(self.task)
        source = self.sources.get(key)
        if not source or account != self.service.store.config("account"):
            raise HTTPException(404, detail={"code": "screening_message_not_found"})
        try:
            raw = await _load_raw(self.service, account, *source)
        except ScreeningError as exc:
            raise HTTPException(
                404 if exc.code == "screening_message_not_found" else 503,
                detail={"code": exc.code},
            ) from None
        if account != self.service.store.config("account"):
            raise HTTPException(409, detail={"code": "screening_account_changed"})
        return raw


def mailbox_routes(index: MailboxIndex) -> APIRouter:
    router = APIRouter(prefix="/mailbox")

    @router.post("/list")
    async def listing(query: ListQuery) -> dict[str, Any]:
        return index.listing(query)

    @router.get("/messages/{key}")
    async def message(key: str) -> dict[str, Any]:
        return await present_message(await index.original(key))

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
