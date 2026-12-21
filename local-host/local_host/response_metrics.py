"""Read-only, account-bound measurements of directly linked mail replies."""

from __future__ import annotations

import re
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from statistics import median

from mailhub.projects import QUOTED
from local_host.frontdesk_reads import WorkspaceReads, _safe
from local_host.mail_index import mail_key, snapshot_key
from local_host.project_discovery import FOOTER
from local_host.resume_screening import ScreeningError
from local_host.screening_mail import _cached_raw, _parsed_cache_key, _raw_cache_key
from local_host.screening_store import cache_identity

_ID = re.compile(r"<[^<>\s]{1,255}>")
_AUTO = re.compile(r"自动回[复覆]|外出答复|auto(?:matic)?[ -]?repl|out of office", re.I)
_REMINDER = re.compile(
    r"再次提醒|再次催促|还请尽快|再次跟进|请尽快回复|\b(?:gentle |friendly )?reminder\b",
    re.I,
)


@dataclass
class _Mail:
    key: str
    subject: str
    sender: str
    at: datetime | None
    mid: str
    parent: str
    to: set[str] | None = None
    cc: set[str] | None = None
    body: str = ""


def _date(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def _address_list(field, person, identities):
    # Header excerpts from parse_mail are capped at 2000 characters.
    if not isinstance(field, str) or len(field) >= 2000:
        return None
    addresses = set()
    for name, addr in getaddresses([field]):
        if "@" not in addr:
            continue
        addresses.add(addr.casefold())
        if name.strip().casefold() == person:
            identities.add(addr.casefold())
    return addresses


def _collect(port, person, projects):
    index = port.chat.mailbox
    if index and index.account == port.account and index.rows:
        rows, sources, links, docs = (
            index.rows,
            index.sources,
            index.links,
            index.documents,
        )
    else:
        saved = port.store.config(snapshot_key(port.account)) or {}
        rows, sources, links, docs = (
            saved.get("rows", []),
            saved.get("sources", {}),
            saved.get("links", {}),
            {},
        )
    identity = cache_identity(port.account)
    people, messages = set(), []
    reads = cached = 0
    for row in rows[:2000]:
        key = row["id"]
        source = sources.get(key)
        subject = _safe(row.get("subject") or "无主题")
        if not subject or not source or mail_key(port.account, source) != key:
            continue
        sender = (row.get("address") or "").casefold()
        # References can name an ancestor or sibling. Only the second field
        # is In-Reply-To, and multiple parents are deliberately ambiguous.
        mid, parent = [*links.get(key, []), "", ""][:2]
        mail = _Mail(key, subject, sender, _date(row.get("date")), mid, parent)
        messages.append(mail)
        doc = docs.get(key)
        if reads >= 250 or (
            doc and not any(p in subject.casefold() or doc.match(p) for p in projects)
        ):
            continue
        reads += 1
        parsed = port.store.cached(_parsed_cache_key(identity, *source))
        if not parsed:
            continue
        cached += 1
        body = QUOTED.split(parsed.get("body_text") or "", maxsplit=1)[0]
        body = FOOTER.split(body, maxsplit=1)[0].strip()
        mail.body = _safe(body)
        if body and not mail.body:
            messages.pop()
            continue
        parsed_mid = parsed.get("message_id")
        if parsed_mid and mid and parsed_mid != mid:
            messages.pop()
            continue
        mail.mid = mid or parsed_mid or ""
        mail.to = _address_list(parsed.get("to"), person, people)
        mail.cc = _address_list(parsed.get("cc"), person, people)
    safe_keys = {mail.key for mail in messages}
    people.update(
        row["address"].casefold()
        for row in rows[:2000]
        if row["id"] in safe_keys
        and "@" in (row.get("address") or "")
        and (row.get("name") or "").strip().casefold() == person
    )
    scope = f"本地索引最近{min(2000, len(rows))}/{len(rows)}封，查到解析缓存{cached}/{reads}封，未实时同步。"
    return messages, people, sources, scope


def _reply_basis(port, source, reply):
    if _AUTO.search(reply.subject):
        return None
    # Auto-Submitted is only present in the original, never fetch it remotely.
    try:
        raw = _cached_raw(
            port.chat.service, _raw_cache_key(cache_identity(port.account), *source)
        )
        if raw is None:
            return "index"
        head = re.split(rb"\r?\n\r?\n", raw[:65536], maxsplit=1)[0]
        if len(head) == 65536:
            return None
        headers = BytesHeaderParser(policy=policy.default).parsebytes(head)
        if (
            str(headers.get("Auto-Submitted", "no")).casefold() != "no"
            or headers.get_content_type() == "multipart/report"
            or headers.get_all("In-Reply-To", []) != [reply.parent]
            or (reply.mid and str(headers.get("Message-ID", "")) != reply.mid)
            or [
                addr.casefold() for _, addr in getaddresses(headers.get_all("From", []))
            ]
            != [reply.sender]
        ):
            return None
        return "original"
    except (ScreeningError, ValueError, TypeError):
        return None


def _reminder_chain(mail, originals, target):
    """Count only explicit reminders from one sender linked to an earlier direct request."""
    n = 0
    while _REMINDER.search(mail.body) and _ID.fullmatch(mail.parent):
        parent = originals.get(mail.parent)
        if not (
            parent
            and parent.sender == mail.sender
            and target in (parent.to or ())
            and parent.at
            and mail.at
            and parent.at < mail.at
        ):
            break
        n += 1
        mail = parent
    return n


def _summarize(port, requests, replies, counts, basis, originals, target):
    times, examples, pending = [], [], {}
    insufficient = unobserved = index_only = after_reminders = 0
    for mail in requests:
        first = None
        hours = None
        status = "insufficient"
        if mail.at and _ID.fullmatch(mail.mid) and counts[mail.mid] == 1:
            candidates = replies.get(mail.mid, [])
            first = min(
                (
                    r
                    for r in candidates
                    if r.at and r.at > mail.at and counts[r.mid] <= 1 and basis(r)
                ),
                key=lambda r: r.at,
                default=None,
            )
            if first:
                hours = round((first.at - mail.at).total_seconds() / 3600, 4)
                times.append(hours)
                after_reminders += _reminder_chain(mail, originals, target) >= 2
                index_only += basis(first) == "index"
                status = "paired"
            elif not candidates:
                status = "unobserved"
        insufficient += status == "insufficient"
        unobserved += status == "unobserved"
        if first and len(examples) < 3:
            examples.append((status, mail, first, hours))
        elif not first:
            pending.setdefault(status, (status, mail, first, hours))
    evidence = []
    for status, mail, first, hours in [*examples, *pending.values()][:3]:
        evidence.append(
            dict(
                status=status,
                request=port._number(mail.key, mail.subject[:120]),
                reply=port._number(first.key, first.subject[:120]) if first else None,
                hours=hours,
            )
        )
    return dict(
        requests=len(requests),
        paired=len(times),
        after_reminders=after_reminders,
        index_only=index_only,
        over_24h=sum(t > 24 for t in times),
        unobserved=unobserved,
        insufficient=insufficient,
        median_hours=round(median(times), 4) if times else None,
        min_hours=min(times, default=None),
        max_hours=max(times, default=None),
        evidence=evidence,
    )


def response_metrics(port: WorkspaceReads, person: str, projects: list[str]) -> dict:
    """Summarize each project using the same bounded sample and identity."""
    if not port._current():
        port.links.clear()
        return dict(coverage="邮箱未连接或已切换", results=[])
    if (
        not isinstance(projects, list)
        or not 1 <= len(projects) <= 4
        or any(
            not isinstance(s, str)
            or not 1 <= len(s.strip()) <= 64
            or _safe(s) != s.strip()
            for s in [person, *projects]
        )
    ):
        return dict(coverage="请提供联系人显示名和一至四个简短的项目名称", results=[])
    person = person.strip().casefold()
    labels = {p.strip().casefold(): p.strip() for p in projects}
    messages, people, sources, scope = _collect(port, person, labels)
    if not port._current():
        port.links.clear()
        return dict(coverage="邮箱已切换", results=[])
    if len(people) != 1:
        issue = "显示名对应多个地址" if people else "未能通过显示名确定邮箱"
        return dict(coverage=scope + issue + "，无法可靠配对。", results=[])
    target = people.pop()
    counts = Counter(m.mid for m in messages if m.mid)
    originals = {m.mid: m for m in messages if counts[m.mid] == 1}
    replies = defaultdict(list)
    checked = {}

    def basis(reply):
        if reply.key not in checked:
            checked[reply.key] = _reply_basis(port, sources[reply.key], reply)
        return checked[reply.key]

    for mail in messages:
        if mail.sender == target and _ID.fullmatch(mail.parent):
            replies[mail.parent].append(mail)
    name = re.escape(person)
    action = r"(?:负责|确认|处理|回复|反馈|跟进|安排|提供|提交|核对|完成|协调|补充|更新|发送|检查|查收|审核|整理|审阅|答复|转交|协助)"
    assigned = re.compile(
        rf"(?:^|[，,。；;！!：:\s])(?:@?{name}[，,：:\s]*(?:please\b|(?:请|麻烦|烦请)(?:你|您)?(?:尽快|及时|先|再|今天|明天)?\s*{action})|"
        rf"(?:请|麻烦|烦请|由)\s*@?{name}[，,：:\s]*(?:尽快|及时|先|再|今天|明天)?{action})",
        re.I,
    )
    results = []
    for term, label in labels.items():
        match = re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", re.I)
        strict: list[_Mail] = []
        direct: list[_Mail] = []
        sent = cc_only = mention_only = missing = 0
        for m in messages:
            if not match.search(m.subject + " " + m.body):
                continue
            if m.sender == target:
                sent += 1
            elif not m.sender or m.to is None:
                missing += 1
            elif target in m.to:
                (strict if assigned.search(m.body) else direct).append(m)
            elif m.cc and target in m.cc:
                cc_only += 1
            elif person in (m.subject + m.body).casefold():
                mention_only += 1
        results.append(
            dict(
                project=label,
                sent=sent,
                cc_only=cc_only,
                mention_only=mention_only,
                missing_headers=missing,
                assigned=_summarize(
                    port, strict, replies, counts, basis, originals, target
                ),
                direct=_summarize(
                    port, direct, replies, counts, basis, originals, target
                ),
            )
        )
    if not port._current():
        port.links.clear()
        return dict(coverage="邮箱已切换", results=[])
    result = dict(
        coverage=scope
        + "按主题或当封正文分项目，可能重叠。assigned 为主送且正文点名请求，direct 为其余主送，均非绩效或完成证明。"
        "sent 是联系人发出数。配对只计该地址直接回复的首封可见邮件，按邮件日期算自然小时。"
        "after_reminders 为配对中有同一发件人连续两次明确提醒的回复链数，不推定迟延。"
        "index_only 是其中缺回复原件、仅据索引头配对数，无法排除所有自动回复。"
        "unobserved 为范围内未见直接回复，insufficient 为时间或关联等证据不足，均不表示未完成。各组优先举至多三个配对。",
        results=results,
    )
    # Subjects help the model distinguish what the reply was about. Prioritize
    # exact statistics and evidence links under the SDK observation limit.
    used = {
        e[k]
        for row in results
        for group in ("assigned", "direct")
        for e in row[group]["evidence"]
        for k in ("request", "reply")
    }
    subjects = {
        str(s["number"]): s["subject"][:72] for s in port.links if s["number"] in used
    }
    if (
        subjects
        and len(json.dumps(dict(result, subjects=subjects), ensure_ascii=False)) <= 6000
    ):
        result["subjects"] = subjects
    return result
