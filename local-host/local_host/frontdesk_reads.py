"""Account-bound, local-only observations for the Frontdesk read tools."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import replace
from typing import Any

from mailhub.projects import QUOTED
from local_host.mail_index import mail_key, snapshot_key
from local_host.organizer import protected
from local_host.project_discovery import EXCLUDE, FOOTER, PRIVATE
from local_host.project_tracking import folders
from local_host.screening_mail import _parsed_cache_key
from local_host.screening_store import cache_identity, valid_mailbox

_SECRET = re.compile(
    r"密码|密钥|令牌|password|passwd|secret|token|bearer\s+|api[ _-]?key|\botp\b|"
    r"\bsk-[\w-]{8,}|[A-Za-z0-9_-]{32,}|[\w.+-]{512,}",
    re.I,
)
_STATUS = {"draft", "sending", "sent", "unknown", "partial", "failed"}


def _safe(value: str | None) -> str:
    # Screen the whole field before clipping so a match cannot split a secret.
    if (
        not value
        or len(value) > 100_000
        or _SECRET.search(value)
        or EXCLUDE.search(value)
        or protected(value)
    ):
        return ""
    clean = PRIVATE.sub("[已略]", value)
    if "@" in clean or "＠" in clean:
        return ""
    return " ".join(clean.replace("\x00", "").split())


def _date(value: str | None) -> str:
    return (
        value[:10] if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value[:10]) else ""
    )


def _snippet(text: str, needle: str) -> str:
    offset = text.casefold().find(needle)
    if offset < 0:
        return ""
    start = max(0, offset - 48)
    return text[start : start + 180]


def _hit(subject, parsed, needle):
    body = QUOTED.split(parsed.get("body_text") or "", maxsplit=1)[0]
    body = FOOTER.split(body, maxsplit=1)[0]
    safe_body = _safe(body)
    snippet = _snippet(safe_body, needle)
    for item in parsed.get("attachments", [])[:32]:
        name = _safe(item.get("name") or "附件")
        if not name or item.get("inline"):
            continue
        excerpt = _snippet(_safe(item.get("text")), needle)
        if excerpt or needle in name.casefold():
            return dict(
                match="附件正文" if excerpt else "附件名",
                attachment=name[:96],
                snippet=excerpt or _snippet(name, needle),
            )
    if snippet:
        return dict(match="正文", snippet=snippet)
    if needle in subject.casefold():
        return dict(
            match="主题",
            snippet=_snippet(subject, needle),
            body_excerpt=safe_body[:180],
        )
    return None


class WorkspaceReads:
    def __init__(self, chat):
        self.chat = chat
        self.store = chat.service.store
        self.account = deepcopy(self.store.config("account") or {})
        self.links: list[dict[str, Any]] = []

    def _current(self):
        return (
            valid_mailbox(self.account)
            and self.account.get("credential_ref")
            and self.account == self.store.config("account")
        )

    def read(self, kind: str, query: str) -> dict:
        if not self._current():
            self.links.clear()
            return dict(coverage="邮箱未连接或已切换", results=[])
        needle = query.strip().casefold()
        if len(query) > 120 or (kind == "search" and not needle):
            return dict(coverage="请使用简短的检索词", results=[])
        if kind == "search":
            scope, rows = (
                "本地邮箱索引最近至多2000封，至多查阅250封缓存的正文和附件片段",
                self._search(needle),
            )
        elif kind == "project":
            scope, rows = "当前邮箱至多200个个人跟踪项目的记录", self._projects(needle)
        elif kind == "outbox":
            scope, rows = (
                "当前邮箱最近至多100条本地发件记录，仅按主题或状态筛选",
                self._outbox(needle),
            )
        else:
            return dict(coverage="不支持的查询", results=[])

        results: list[dict[str, Any]] = []
        for row in rows:
            before = len(self.links)
            for source in row.get("evidence", [row]):
                if key := source.pop("_key", None):
                    source["number"] = self._number(key, source["subject"])
            if len(json.dumps([*results, row], ensure_ascii=False)) > 3300:
                del self.links[before:]
                break
            results.append(row)
            if len(results) == 8:
                break
        if not self._current():
            self.links.clear()
            return dict(coverage="邮箱已切换", results=[])
        return dict(
            coverage=scope + "，仅列部分可安全展示的结果，未实时同步", results=results
        )

    def _number(self, key, subject):
        for link in self.links:
            if link["id"] == key:
                return link["number"]
        number = len(self.links) + 1
        self.links.append(
            dict(origin="mailbox", id=key, subject=subject, number=number)
        )
        return number

    def _index(self):
        index = self.chat.mailbox
        if index and index.account == self.account and index.rows:
            return index.rows, index.sources, index.documents
        # ensure()/listing() can start IMAP tasks. Read only the existing snapshot.
        saved = self.store.config(snapshot_key(self.account)) or {}
        return saved.get("rows", []), saved.get("sources", {}), {}

    def _search(self, needle):
        rows, sources, documents = self._index()
        directions = folders(self.account)
        identity = cache_identity(self.account)
        reads = 0
        for row in rows[:2000]:
            key = row["id"]
            source = sources.get(key)
            if not source or mail_key(self.account, source) != key:
                continue
            subject = _safe(row.get("subject") or "无主题")
            if not subject:
                continue
            doc = documents.get(key)
            if (
                needle not in subject.casefold()
                and doc
                and not replace(doc, contacts=b"").match(needle)
            ):
                continue
            if reads >= 250:
                break
            reads += 1
            parsed = self.store.cached(_parsed_cache_key(identity, *source)) or {}
            if hit := _hit(subject, parsed, needle):
                direction = directions.get(source[0], "方向待核实")
                if (
                    row.get("address", "").casefold()
                    == self.account["email_address"].casefold()
                ):
                    direction = "本人发出"
                yield dict(
                    _key=key,
                    subject=subject[:120],
                    date=_date(row.get("date")),
                    direction=direction,
                    **hit,
                )

    def _projects(self, needle):
        if not self.chat.personal:
            return
        account, state = self.chat.personal.tracker.current()
        if account != self.account:
            return
        _, sources, _ = self._index()
        for group in state.get("report", {}).get("groups", [])[:200]:
            name = _safe(group["name"])
            if not name:
                continue
            status = _safe(group.get("status"))[:120]
            summary = _safe(group.get("summary"))[:180]
            tasks = [
                (t, text)
                for t in group.get("tasks", [])[:100]
                if (text := _safe(t["text"]))
            ]
            relevant = [(t, text) for t, text in tasks if needle in text.casefold()]
            if (
                not relevant
                and needle not in " ".join([name, status, summary]).casefold()
            ):
                continue
            chosen = sorted(
                relevant or tasks, key=lambda pair: pair[0].get("done", False)
            )[:4]
            wanted = {t.get("source") for t, _ in chosen}
            evidence = []
            recent = group.get("sources", [])[:100]
            for s in sorted(recent, key=lambda s: s["id"] not in wanted):
                subject = _safe(s.get("subject") or "无主题")
                if not subject:
                    continue
                item = dict(
                    subject=subject[:120],
                    date=_date(s.get("at")),
                    quote=_safe(s.get("quote"))[:140],
                )
                ref = state.get("sources", {}).get(s["id"])
                if ref:
                    source = (ref["folder"], ref["validity"], ref["uid"])
                    key = mail_key(self.account, source)
                    if tuple(sources.get(key, ())) == source:
                        item["_key"] = key
                evidence.append(item)
                if len(evidence) >= 3:
                    break
            yield dict(
                name=name[:100],
                status=status,
                summary=summary,
                evidence=evidence,
                tasks=[
                    dict(
                        text=text[:140],
                        done=bool(t.get("done")),
                        due=_date(t.get("due")),
                        estimated=bool(t.get("estimated")),
                    )
                    for t, text in chosen
                ],
            )

    def _outbox(self, needle):
        if not self.chat.mail:
            return
        for record in self.chat.mail.outbox.list():
            subject = _safe(record.get("subject") or "无主题")
            status = record["status"]
            if (
                subject
                and status in _STATUS
                and (needle in subject.casefold() or needle == status)
            ):
                yield dict(
                    subject=subject[:120],
                    status=status,
                    date=_date(record.get("updated_at")),
                )
