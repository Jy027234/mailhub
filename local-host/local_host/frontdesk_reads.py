"""Account-bound, local-only observations for the Frontdesk read tools."""

from __future__ import annotations

import json
import re
from collections import Counter
from copy import deepcopy
from datetime import datetime
from itertools import zip_longest
from typing import Any

from mailhub.projects import BUSINESS_TZ, QUOTED
from local_host.attachment_parser import parse_mail
from local_host.mail_index import mail_key, snapshot_key
from local_host.mail_index import query_terms as _terms
from local_host.organizer import protected
from local_host.project_discovery import EXCLUDE, FOOTER, PRIVATE
from local_host.project_tracking import folders
from local_host.resume_screening import ScreeningError
from local_host.screening_mail import _cached_raw, _parsed_cache_key, _raw_cache_key
from local_host.screening_store import cache_identity, valid_mailbox

_SENSITIVE_NAME = (
    r"密码|密钥|令牌|password|passwd|secret|token|bearer\s+|api[ _-]?key|\botp\b|"
    r"\bsk-[\w-]{8,}"
)
_SECRET = re.compile(_SENSITIVE_NAME + r"|[A-Za-z0-9_-]{32,}|[\w.+-]{512,}", re.I)
_STATUS = {"draft", "sending", "sent", "unknown", "partial", "failed"}
_OPAQUE_FILE = re.compile(r"[A-Za-z0-9_-]{32,}(\.[a-zA-Z0-9]{1,8})?")


def _safe(value: str | None, *, lines=False) -> str:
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
    # Strip nonprinting controls before budgeting escaped JSON for a page.
    clean = re.sub(r"[\x00-\x08\x0e-\x1f]", "", clean)
    if lines:
        return "\n".join(line.strip() for line in clean.splitlines() if line.strip())
    return " ".join(clean.split())


def _body(parsed, *, lines=False):
    body = QUOTED.split(parsed.get("body_text") or "", maxsplit=1)[0]
    return _safe(FOOTER.split(body, maxsplit=1)[0], lines=lines)


def _attachment_name(item):
    name = item.get("name") or "附件"
    # Mail clients also generate opaque MIME filenames. Never expose those
    # identifiers. Still screen both the original name and the text independently.
    if match := _OPAQUE_FILE.fullmatch(name):
        if not (
            protected(name)
            or EXCLUDE.search(name)
            or re.search(_SENSITIVE_NAME, name, re.I)
        ):
            return "附件" + (match[1] or "")
    return _safe(name)


def _date(value: str | None) -> str:
    return (
        value[:10] if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value[:10]) else ""
    )


def _mail_time(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo:
            return stamp.astimezone(BUSINESS_TZ).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError):
        pass
    return _date(value)


def _snippet(text: str, needle: str) -> str:
    offset = text.casefold().find(needle)
    if offset < 0:
        return ""
    start = max(0, offset - 48)
    return text[start : start + 180]


def _contains(text: str, term: str) -> bool:
    if re.fullmatch(r"\d{4}-\d{2}", term):
        return bool(re.search(r"(?<![a-z0-9_-])" + term + r"(?![a-z0-9])", text))
    # Do not treat e.g. a request for PN-123 as evidence for PN-1234.
    if re.search(r"[0-9]", term) and re.fullmatch(r"[a-z0-9_/.-]+", term):
        return bool(
            re.search(r"(?<![a-z0-9_-])" + re.escape(term) + r"(?![a-z0-9_-])", text)
        )
    return term in text


def _hit(subject, name, date, parsed, terms):
    # Match only safe fields, even when a compressed index hit suggested a candidate.
    remaining = set(terms)
    fields = []
    hit = {}

    def include(label, value, attachment=""):
        folded = value.casefold()
        found = [t for t in terms if t in remaining and _contains(folded, t)]
        if not found:
            return
        remaining.difference_update(found)
        if label not in fields:
            fields.append(label)
        if label in ("正文", "附件名", "附件正文") and not hit:
            hit["snippet"] = _snippet(value, found[0])
            if attachment:
                hit["attachment"] = attachment[:96]

    include("主题", subject)
    include("日期", date)
    include("发件人", name)
    for field, label in (("sender", "发件人"), ("to", "收件人"), ("cc", "抄送人")):
        if remaining:
            include(label, _safe(str(parsed.get(field) or "")).replace("[已略]", ""))
    safe_body = _body(parsed, lines=True)
    include("正文", safe_body)
    for item in parsed.get("attachments", [])[:32]:
        if not remaining:
            break
        name = _attachment_name(item)
        if not name or item.get("inline"):
            continue
        include("附件名", name, name)
        include("附件正文", _safe(item.get("text")), name)
    if remaining:
        return None
    if not hit:
        hit.update(snippet=subject[:120], body_excerpt=safe_body[:180])
        if safe_body and len(safe_body) <= 1800 and not parsed.get("issues"):
            hit["_body"] = safe_body
    return dict(match="、".join(fields), **hit)


def _fits(data, *, chars=3050, size=None):
    payload = json.dumps(data, ensure_ascii=False)
    return len(payload) <= chars and (not size or len(payload.encode()) <= size)


def _pending_digest(items, total):
    pending = Counter(
        (item["text"], item["due"], item["estimated"])
        for item in sorted(items, key=lambda item: item["due"] or "9999")
    )
    lines = []
    truncated = len(items) < total
    for (text, due, estimated), count in pending.items():
        prefix = (("估算" if estimated else "明确") + due + " ") if due else ""
        suffix = f" ×{count}" if count > 1 else ""
        limit = 65 - len(prefix) - len(suffix)
        if len(text) > limit:
            truncated = True
            text = text[: limit - 1] + "…"
        line = prefix + text + suffix
        if not _fits([*lines, line], chars=1800):
            truncated = True
            break
        lines.append(line)
    return dict(pending_digest=lines, pending_truncated=truncated)


class WorkspaceReads:
    def __init__(self, chat):
        self.chat = chat
        self.store = chat.service.store
        self.account = deepcopy(self.store.config("account") or {})
        self.links: list[dict[str, Any]] = []
        self._matches: dict[tuple[str, ...], set[str]] = {}
        self.draft_project = ""
        self._draft_pages = None
        # Only the native, expandable view opts into larger detail pages.
        self.project_page_chars = 5500
        self._local_parses = {}

    def _current(self):
        return (
            valid_mailbox(self.account)
            and self.account.get("credential_ref")
            and self.account == self.store.config("account")
        )

    def read(self, kind: str, query: str, *, offset: int = 0) -> dict:
        if not self._current():
            self.links.clear()
            self._matches.clear()
            return dict(coverage="邮箱未连接或已切换", results=[])
        needle = query.strip().casefold()
        if len(query) > 120 or (kind == "search" and not needle):
            return dict(coverage="请使用简短的检索词", results=[])
        if type(offset) is not int or offset < 0:
            return dict(coverage="请使用非负整数 offset", results=[])
        meta: dict[str, Any] = {}
        if kind == "search":
            terms = tuple(sorted(_terms(needle)))
            rows, scope = self._search(terms)
            # Count whole result sets, independent of what fits in a page or is cited.
            keys = {row["_key"] for row in rows}
            self._matches.pop(terms, None)
            self._matches[terms] = keys
            if len(self._matches) > 1:
                previous = next(k for k in reversed(self._matches) if k != terms)
                meta.update(
                    cross_search_union=len(set().union(*self._matches.values())),
                    overlap_previous=len(keys & self._matches[previous]),
                )
        elif kind == "project":
            rows, meta = self._projects(needle)
            terms = _terms(needle) if needle else ()
            scope = (
                "项目明细，matched 计分段，matched_projects 计项目"
                if terms
                else "当前邮箱项目总览，统计覆盖全部跟踪项目，不含原件"
            )
        elif kind == "outbox":
            scope = "当前邮箱最近至多100条本地发件记录，仅按主题或状态筛选"
            rows = list(self._outbox(needle))
        else:
            return dict(coverage="不支持的查询", results=[])

        results: list[dict[str, Any]] = []
        if kind == "project":
            budget = {"chars": self.project_page_chars if terms else 5500}
        else:
            budget = {"size": 5900}
        for row in rows[offset : offset + 8]:
            # Include one intact short body when the envelope alone matched.
            # Lists still paginate, and a long or non-leading item is expandable.
            body = row.pop("_body", None)
            if body and not results and _fits(body, chars=2000, size=3000):
                row.update(body_excerpt=body, visible_body_complete=True)
            before = len(self.links)
            for source in row.get("evidence", [row]):
                if key := source.pop("_key", None):
                    source["number"] = self._number(key, source["subject"])
            if not _fits([*results, row], **budget):
                del self.links[before:]
                break
            results.append(row)
        if not self._current():
            self.links.clear()
            self._matches.clear()
            return dict(coverage="邮箱已切换", results=[])
        cursor = offset + len(results)
        if kind == "search" or (kind == "project" and terms):
            numbers = {
                s["number"]
                for row in results
                for s in row.get("evidence", [row])
                if "number" in s
            }
            scope += f"，本页 {len(results)} 条，可定位原件 {len(numbers)} 封（number）"
        if cursor < len(rows):
            meta.update(next_offset=cursor)
        if not rows:
            meta["hint"] = (
                "各词须同时命中。先只查稳定的显示名或主题，再按 number 读原件；可尝试其他语言或简称。"
                if kind == "search"
                else "本地未命中，可缩短关键词或留空查看。"
            )
        return dict(
            coverage=scope + "，仅列可安全展示的结果，未实时同步",
            matched=len(rows),
            has_more=cursor < len(rows),
            results=results,
            **meta,
        )

    def coverage_mark(self, search):
        # Only allocated source numbers survive pagination. Do not count the same
        # source twice, even if another search returned a different excerpt.
        return len(self.links), set().union(*self._matches.values()) if search else None

    def coverage_since(self, mark, page):
        boundary, previous = mark
        sources = [s for row in page["results"] for s in row.get("evidence", [row])]
        numbered = {s["number"] for s in sources if "number" in s}
        counts = dict(
            new_sources=sum(n > boundary for n in numbered),
            seen_sources=sum(n <= boundary for n in numbered),
            total_sources=len(self.links),
            unnumbered=sum("number" not in s for s in sources),
        )
        if previous is not None:
            current = set().union(*self._matches.values())
            counts.update(
                new_matches=len(current - previous), total_matches=len(current)
            )
        return counts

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

    def project_version(self):
        """Bind projected facts and resolvable sources, even for an in-place tracker edit."""
        if not self.chat.personal:
            return None
        account, state = self.chat.personal.tracker.current()
        if account != self.account or not self._current():
            raise PermissionError("workspace_changed")
        return self._project_version(state, self._index()[1])

    @staticmethod
    def _project_version(state, sources):
        from local_host.resume_screening import cache_key

        return cache_key(
            state.get("report", {}).get("groups", []), state.get("sources", {}), sources
        )

    def validate_links(self, links):
        """Restore only the host's own ordinal mapping for this exact turn."""
        sources = self._index()[1]
        for n, link in enumerate(links, 1):
            ref = sources.get(link["id"])
            if (
                not ref
                or link["number"] != n
                or link["origin"] != "mailbox"
                or mail_key(self.account, ref) != link["id"]
            ):
                raise PermissionError("source_changed")

    def restore_links(self, links):
        self.validate_links(links)
        self.links[:] = links

    def _parsed(self, source, *, targeted=False):
        # Tracking may already have stored the MIME message before indexing.
        # Never start IMAP, write a cache entry or send a file to a parser here.
        identity = cache_identity(self.account)
        key = _parsed_cache_key(identity, *source)
        cached = self.store.cached(key)
        if cached:
            return cached
        if key in self._local_parses:
            return self._local_parses[key]
        # Keep a cold scan bounded. A numbered original remains directly readable.
        if not targeted and len(self._local_parses) >= 12:
            return {}
        try:
            raw = _cached_raw(self.chat.service, _raw_cache_key(identity, *source))
            if not raw:
                return {}
            parsed = parse_mail(self.chat.service, raw, identity, local_only=True)
        except (ScreeningError, ValueError, OSError, LookupError):
            return {}
        self._local_parses[key] = parsed
        return parsed

    def original(self, number, *, part=0, offset=0):
        """Resolve a host-issued number against the current mailbox, never a model ID."""
        if (
            not self._current()
            or not 1 <= number <= len(self.links)
            or min(part, offset) < 0
        ):
            raise LookupError("unknown_source")
        link = self.links[number - 1]
        self.validate_links(self.links)
        rows, sources, _ = self._index()
        key = link["id"]
        row = next((r for r in rows if r["id"] == key), None)
        source = tuple(sources[key])
        if not row or mail_key(self.account, source) != key:
            raise PermissionError("source_changed")
        subject = _safe(row.get("subject") or "无主题")
        if not subject:
            raise PermissionError("source_unavailable")
        parsed = self._parsed(source, targeted=True)
        if not self._current() or tuple(self._index()[1].get(key, ())) != source:
            raise PermissionError("source_changed")
        files = [f for f in parsed.get("attachments", []) if not f.get("inline")]
        if part > len(files):
            raise LookupError("unknown_part")
        page = dict(
            number=number,
            subject=subject[:120],
            at=_mail_time(row.get("date")),
            part=part,
            offset=offset,
            attachment_count=len(files),
        )
        if part:
            item = files[part - 1]
            name = _attachment_name(item)
            text = _safe(item.get("text"), lines=True) if name else ""
            page.update(name=name[:96], extraction=item.get("status", "unknown"))
        else:
            text = _body(parsed, lines=True)
            page["attachments"] = [
                dict(
                    part=i,
                    name=_attachment_name(f)[:64],
                    extraction=f.get("status", "unknown"),
                )
                for i, f in enumerate(files[:12], 1)
            ]
        if offset > len(text):
            raise LookupError("invalid_offset")
        page["coverage"] = (
            "本地可展示文本，正文不含签名及引用历史。附件按 part 从 1 至 attachment_count 分别读取。"
            if text
            else "本地无可展示文本，可能未解析、内容受保护或为空，不能据此排除。"
        )
        if parsed.get("issues"):
            page["coverage"] += "原件解析存在限制，请核对原件。"
        # Keep the standard Assist observation intact, including its continuation.
        end = min(offset + 4800, len(text))
        while end > offset and not _fits(dict(page, text=text[offset:end]), chars=5650):
            end = offset + (end - offset) // 2
        page.update(text=text[offset:end], has_more=end < len(text))
        if page["has_more"]:
            page["next_offset"] = end
        return page

    def _search(self, terms):
        rows, sources, documents = self._index()
        directions = folders(self.account)
        reads = cached = 0
        matches = []
        for row in rows[:2000]:
            key = row["id"]
            source = sources.get(key)
            if not source or mail_key(self.account, source) != key:
                continue
            subject = _safe(row.get("subject") or "无主题")
            if not subject:
                continue
            name = _safe(row.get("name")).replace("[已略]", "")
            at = _mail_time(row.get("date"))
            date = at[:10]
            doc = documents.get(key)
            header = " ".join([subject, name, date]).casefold()
            if doc and any(t not in header and not doc.match(t) for t in terms):
                continue
            parsed = {}
            if reads < 250:
                reads += 1
                parsed = self._parsed(source)
                cached += bool(parsed)
            if hit := _hit(subject, name, date, parsed, terms):
                direction = directions.get(source[0], "方向待核实")
                if (
                    row.get("address", "").casefold()
                    == self.account["email_address"].casefold()
                ):
                    direction = "本人发出"
                hit["content_available"] = bool(parsed)
                hit["attachment_count"] = (
                    sum(not f.get("inline") for f in parsed.get("attachments", []))
                    if parsed
                    else None
                )
                matches.append(
                    dict(
                        _key=key,
                        subject=subject[:120],
                        date=date,
                        at=at,
                        direction=direction,
                        **hit,
                    )
                )
        matches.sort(key=lambda row: row["at"], reverse=True)
        return matches, (
            f"本地最近{min(len(rows), 2000)}/{len(rows)}封索引，核对{cached}封缓存"
            "（按北京时间从新到旧，首页第一条为最近命中；最多读取250封，仅已解析的联系人显示名、正文和附件节选，抄送可能缺失）"
        )

    def _projects(self, needle):
        if not self.chat.personal:
            return [], {}
        account, state = self.chat.personal.tracker.current()
        if account != self.account:
            return [], {}
        groups = state.get("report", {}).get("groups", [])
        _, sources, _ = self._index()
        terms = _terms(needle) if needle else ()
        meta = dict(
            total_projects=len(groups),
            open_tasks=0,
            matched_projects=0,
            explicit_due_tasks=0,
            estimated_due_tasks=0,
        )
        rows = []
        for index, group in enumerate(groups):
            tasks = group.get("tasks", [])
            pending = [t for t in tasks if not t.get("done")]
            dated = [t for t in pending if _date(t.get("due"))]
            estimated = sum(bool(t.get("estimated")) for t in dated)
            counts = dict(
                open_tasks=len(pending),
                explicit_due_tasks=len(dated) - estimated,
                estimated_due_tasks=estimated,
            )
            for field, count in counts.items():
                meta[field] += count
            name = _safe(group["name"])
            if not name:
                continue
            status = _safe(group.get("status"))
            summary = _safe(group.get("summary"))
            latest = _date(group.get("latest") or group.get("last_at"))
            if not latest:
                latest = max(
                    (_date(s.get("at")) for s in group.get("sources", [])), default=""
                )
            base = dict(
                name=name[:100],
                latest=latest,
                status=status[:120],
                **counts,
                task_count=len(tasks),
            )
            if not terms:
                # Keep the rollup independent of the volume of each project's mail.
                rows.append(dict(base, summary=summary[:60], tasks=[], evidence=[]))
                meta["matched_projects"] += 1
                continue

            header = " ".join([name, status, summary, latest]).casefold()
            missing = [t for t in terms if not _contains(header, t)]
            # Re-evaluate the current query and scope even after a draft write.
            # Only the full projection of the chosen project can be shared.
            reuse = self.draft_project == name and not missing
            if reuse:
                version = (index, self._project_version(state, sources))
                if self._draft_pages and self._draft_pages[0] == version:
                    meta["matched_projects"] += 1
                    rows.extend(deepcopy(self._draft_pages[1]))
                    continue
                start = len(rows)
            selected = []
            safe_pending = []
            for task in tasks:
                text = _safe(task.get("text"))
                if not text:
                    continue
                item = dict(
                    text=text[:220],
                    done=bool(task.get("done")),
                    due=_date(task.get("due")),
                    estimated=bool(task.get("estimated")),
                )
                for field in ("quote", "completion"):
                    if quote := _safe(task.get(field)):
                        item[field] = quote[:120]
                if task.get("manual_date"):
                    item["manual_date"] = True
                if not item["done"]:
                    safe_pending.append(item)
                content = " ".join(
                    [
                        text,
                        item["due"],
                        item.get("quote", ""),
                        item.get("completion", ""),
                    ]
                ).casefold()
                if all(_contains(content, t) for t in missing):
                    selected.append((task, item))
            selected.sort(key=lambda pair: (pair[1]["done"], pair[1]["due"] or "9999"))
            wanted = {
                task.get(field)
                for task, _ in selected
                for field in ("source", "closed_by", "date_source")
            }
            evidence = []
            for source in group.get("sources", []):
                subject = _safe(source.get("subject") or "无主题")
                if not subject:
                    continue
                quote = _safe(source.get("quote"))
                progress = _safe(source.get("progress"))
                date = _date(source.get("at"))
                content = " ".join([subject, quote, progress, date]).casefold()
                direct = all(_contains(content, t) for t in missing)
                if not direct and source["id"] not in wanted:
                    continue
                item = dict(
                    subject=subject[:120],
                    date=date,
                    quote=quote[:140],
                    progress=progress[:160],
                )
                if source.get("partial"):
                    item["partial"] = True
                ref = state.get("sources", {}).get(source["id"])
                if ref:
                    origin = (ref["folder"], ref["validity"], ref["uid"])
                    key = mail_key(self.account, origin)
                    if tuple(sources.get(key, ())) == origin:
                        item["_key"] = key
                evidence.append(item)
            if missing and not (selected or evidence):
                continue
            meta["matched_projects"] += 1
            base.update(
                summary=summary[:240],
                matched_tasks=len(selected),
                source_count=len(evidence),
            )
            if self.project_page_chars > 5500:
                base["filtered"] = bool(missing)
            row = dict(
                base,
                tasks=[],
                evidence=[],
                **_pending_digest(safe_pending, len(pending)),
            )
            # Interleave open work and recent evidence so both survive a long first page.
            for pair, source in zip_longest(selected, evidence):
                for field, record in (
                    ("tasks", pair[1] if pair else None),
                    ("evidence", source),
                ):
                    if record is None:
                        continue
                    row[field].append(record)
                    if not _fits(row, chars=self.project_page_chars - 150):
                        row[field].pop()
                        rows.append(row)
                        row = dict(base, tasks=[], evidence=[])
                        row[field].append(record)
            rows.append(row)
            if reuse:
                # read() assigns this query's source numbers after pagination.
                self._draft_pages = version, deepcopy(rows[start:])
        if terms:
            rows.sort(
                key=lambda row: (
                    not all(_contains(row["name"].casefold(), t) for t in terms)
                )
            )
        return rows, meta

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
