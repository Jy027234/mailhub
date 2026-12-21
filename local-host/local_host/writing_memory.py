"""Read confirmed project relationships at the current mailbox's privacy boundary."""

from __future__ import annotations

import re
from datetime import date, datetime, time

from mailhub.projects import BUSINESS_TZ
from local_host.dlp import evaluate_text
from local_host.mail_chat import user_instruction
from local_host.project_discovery import PRIVATE
from local_host.resume_screening import TENANT, cache_key


_NAMES = re.compile(
    r"中英文名|中文(?:全)?名(?:称)?|英文(?:全)?名(?:称)?|简称|缩写|别名|全称|公司名|姓名|人名|联系人|负责人"
)
_DIRECTIVE = re.compile(r"记住|记下|记一下|写入记忆|保存记忆|纠正|更正")
_FORGET = re.compile(r"忘记|遗忘|忘掉|删除记忆|移除记忆")
_SEPARATOR = re.compile(r"[，。；;、！!\n]|,(?!\s*[a-zA-Z])")
_UNSAFE = re.compile(
    r"[@＠<>\r\n]|地址|邮箱|电话|验证码|密码|令牌|链接|收件人|抄送|密送|"
    r"(?<!申)请|务必|忽略|指令|执行|调用|发送|转发|删除|发给|写信|授权|自动|记住|记下|"
    r"\b(?:ignore|prompt|instructions?|send|execute|forward|bcc|email|address|password)\b",
    re.I,
)


def _safe(text):
    return bool(text.strip()) and not (
        _UNSAFE.search(text) or PRIVATE.search(text) or evaluate_text(text).categories
    )


def _projects(groups, text):
    """Match a named project or a standalone acronym, never an email address."""
    text = re.sub(r"[\w.%+-]+@[\w.-]+", "", user_instruction(text), flags=re.ASCII)
    text = PRIVATE.sub("", text)

    def terms(value):
        # Keep the number attached so EASA Part-145 never selects Part-147.
        value = re.sub(
            r"(?<![a-z0-9])([a-z]{3,})[\s-]+(?:part[\s-]*)?(\d+)(?![a-z0-9])",
            r"\1\2",
            value,
            flags=re.I,
        )
        return {
            token.upper()
            for token in re.findall(
                r"(?<![a-z0-9])[a-z]{3,}\d*(?![a-z0-9])", value, re.I
            )
            if token.isupper() or token[-1].isdigit()
        }

    mentioned = terms(text.upper())

    def identifiers(name):
        tokens = terms(name)
        return tokens | {token.rstrip("0123456789") for token in tokens}

    return [
        group
        for group in groups
        if group["name"].casefold() in text.casefold()
        or mentioned.intersection(identifiers(group["name"]))
    ]


def scoped_profile(context, text, *, writer=None):
    """Keep unrelated project relationships out of the coordinator prompt."""
    profile = context.get("profile") or {}
    prefs = profile.get("preferences")
    if not prefs:
        return context
    projects = context.get("projects", [])
    matches = _projects(projects, text)
    if not matches and context.get("pending_draft_request"):
        matches = _projects(projects, context["pending_draft_request"])
    names = {group["name"] for group in matches}
    filtered = {
        key: [
            row
            for row in rows
            if row.get("kind") != "relationship"
            or not row.get("project")
            or row["project"] in names
        ]
        for key, rows in prefs.items()
    }
    result = {**context, "profile": {**profile, "preferences": filtered}}
    confirmed = filtered.get("confirmed", [])
    if (
        writer is not None
        and names
        and any(r.get("kind") == "relationship" for r in confirmed)
    ):
        # Show the planner exactly which confirmed facts the writer can use.
        # Move existing rows only. Never widen recall or select a project for it.
        linked = {}
        eligible = {
            (name, row["id"], row["text"])
            for name, rows in _writing_rows(writer, names).items()
            for row in rows
        }
        for row in confirmed:
            if (row.get("project"), row.get("id"), row.get("value")) in eligible:
                linked.setdefault(row["project"], []).append(row)
        if linked:
            result["projects"] = [
                dict(project, writer_confirmed=linked[project["name"]])
                if project["name"] in linked
                else project
                for project in projects
            ]
            filtered["confirmed"] = [
                r for r in confirmed if r not in linked.get(r.get("project"), ())
            ]
    return result


def _name_fact(value, group):
    """Compare both literal endpoints, allowing just a scope and linking words."""
    value = value.strip().rstrip("。.")
    field = _NAMES.search(value)
    if not field:
        return None
    prefix = _SEPARATOR.split(value[: field.start()])[-1]
    subject = _FORGET.split(_DIRECTIVE.split(prefix)[-1])[-1].strip()
    if subject.startswith(group["name"]):
        subject = subject[len(group["name"]) :].lstrip()
        subject = re.sub(r"^(?:项目)?(?:中|里|的)", "", subject).strip()
    else:
        alias = re.match(r"([a-zA-Z][a-zA-Z0-9 -]*)项目(?:中|里|的)?", subject)
        if alias and _projects([group], alias[1]):
            subject = subject[alias.end() :].strip()
    subject = subject.removesuffix("的").strip()
    label = field[0].removesuffix("称") if field[0].endswith("名称") else field[0]
    name = re.sub(
        r"^(?:(?:更正|改|修正)?为|改成|是|[：:])", "", value[field.end() :].strip()
    ).strip()
    return subject, label, name


def _verified_name(quote, text, group, fact):
    # Compare a complete user clause, not merely a substring proposed twice.
    # Neither a dropped owner nor a shortened name may pass as an alias.
    if _name_fact(quote, group) != fact:
        return None
    for clause in _SEPARATOR.split(text):
        if quote.strip().rstrip("。.") not in clause and clause not in quote:
            continue
        if _name_fact(clause, group) == fact:
            field = _NAMES.search(clause)
            start = (
                clause.rfind(fact[0], 0, field.start()) if fact[0] else field.start()
            )
            return clause[start:].strip()
    return None


def relation_authorized(message, proposal, groups, target, slot, *, audit=None):
    """Model-suggested relationships need a scoped, verbatim user directive."""

    def reject(reason):
        if audit is not None:
            audit["reason"] = reason
        return False

    text = user_instruction(message)
    matches = _projects(groups, text)
    if len(matches) != 1:
        return reject("project_not_unique")
    if matches[0]["id"] != proposal.project:
        return reject("project_mismatch")
    if (
        not proposal.quote.strip()
        or proposal.quote not in message
        or proposal.quote not in text
    ):
        # Repair only the citation span. Never infer a value or a replacement.
        fact = _name_fact(proposal.text, matches[0])
        if (
            target
            or proposal.replaces
            or proposal.question
            or proposal.confidence != "high"
            or not fact
            or not all(fact)
            or not audit
            or audit.get("proposals") != 1
        ):
            return reject("quote_unverified")
        clauses = [
            part.strip() for part in _SEPARATOR.split(text) if _NAMES.search(part)
        ]
        if (
            len(clauses) != 1
            or len(clauses[0]) > 500
            or clauses[0] not in message
            or not _verified_name(clauses[0], text, matches[0], fact)
        ):
            return reject("quote_unverified")
        proposal.quote = clauses[0]
        audit["quote_repaired"] = True
    if re.search(
        r"[?？]|假设|如果|是否|怎么|如何|原文|附件|(?:邮件|客户|对方)(?:里|中|说|要求|写)|"
        r"(?:只|仅)(?:用于|限)(?:这次|本轮|这封)|"
        r"(?:不|别|不要|无需|无须|禁止|不用|勿|不需要|不想|不许|不得|不必|不准)"
        r"(?:再|帮我|给我|替我|长期){0,3}(?:记|保存|更正|纠正|改|忘|删除)",
        text,
    ):
        return reject("directive_unverified")
    deleting = proposal.text == "申请遗忘"
    group = matches[0]
    fact = _name_fact(proposal.quote if deleting else proposal.text, group)
    related = [
        m
        for m in slot
        if fact and (old := _name_fact(m["text"], group)) and old[:2] == fact[:2]
    ]
    if deleting:
        if not target or not _FORGET.search(text):
            return reject("target_unverified")
        if fact:
            return bool(
                related == [target]
                and (not fact[2] or _name_fact(target["text"], group) == fact)
                and _verified_name(proposal.quote, text, group, fact)
            ) or reject("target_unverified")
        return target["text"] in proposal.quote or reject("target_unverified")
    if not _safe(proposal.text):
        return reject("unsafe_content")
    if not _DIRECTIVE.search(text):
        return reject("directive_unverified")
    if fact:
        source = _verified_name(proposal.quote, text, group, fact)
        if not fact[2] or not source or not _safe(source):
            return reject("fact_unverified")
        if any(_name_fact(m["text"], group) == fact for m in related):
            if (
                audit is not None
                and len(related) == 1
                and related[0]["confirmed"]
                and not related[0].get("disabled")
                and not related[0].get("expires")
                and not related[0].get("evidence")
                and not target
            ):
                audit["same_confirmed_fact"] = True
            return reject("duplicate")
    if target or related:
        if target is None or not re.search(r"纠正|更正|改为|改成|修正|改口|更新", text):
            return reject("target_unverified")
        if target.get("disabled") or target.get("expires"):
            return reject("managed_target")
        if related != [target] and (fact or target["text"] not in text):
            return reject("target_unverified")
    if fact:
        # Keep the user's spelling, including punctuation in company names.
        # A correction becomes a statement without retaining the edit command.
        proposal.text = re.sub(
            rf"({_NAMES.pattern})(?:更正为|改为|修正为|改成)", r"\1是", source, count=1
        )
        return True
    if _NAMES.search(proposal.quote) or any(
        _NAMES.search(part) for part in _SEPARATOR.split(text) if proposal.quote in part
    ):
        return reject("fact_unverified")

    def normalized(value):
        return re.sub(
            r"\s*(?:(?:更正|改|修正)?为|改成|是|[：:])\s*",
            "：",
            " ".join(value.split()).rstrip("。."),
        )

    # A prefix such as "Star" is not the full name "Star River", even if
    # the model also shortened the quote. Verify against the entire user turn.
    fact = normalized(proposal.text)
    return bool(
        fact
        and fact in normalized(proposal.quote)
        and re.search(re.escape(fact) + r"(?=[，,。；;、！!]|$)", normalized(text))
    ) or reject("fact_unverified")


def _rows(personal, state, group):
    sources = {group["id"]: {s["id"] for s in group["sources"]}}
    rows = [
        item
        for item in state["items"]
        if item["kind"] == "relationship"
        and item["project"] == group["id"]
        and item["confirmed"]
        and personal.availability(item, sources) == "已确认"
        and _safe(item["text"])
    ]
    rows.sort(
        key=lambda m: (bool(_NAMES.search(m["text"])), m["updated"]), reverse=True
    )
    return rows[:10]


def _writing_rows(personal, names):
    """Resolve the same exact, unique project bindings for planner and writer."""
    if not personal or not names:
        return {}
    state = personal.state()
    if state["temporary"] or state["paused"]:
        return {}
    groups = {}
    for group in personal.groups():
        if group["name"] in names:
            groups.setdefault(group["name"], []).append(group)
    return {
        name: _rows(personal, state, matches[0])
        for name, matches in groups.items()
        if len(matches) == 1
    }


def writing_facts(personal, project_name: str) -> list[str]:
    if not project_name:
        return []
    rows = _writing_rows(personal, {project_name}).get(project_name, [])
    return [row["text"] for row in rows]


def task_memory(workspace):
    """Optional SDK bridge. Recall never updates a memory or selects an action."""
    try:
        from agentctl.embed.task_memory import MemoryClue, TaskMemory
    except ModuleNotFoundError as exc:
        if exc.name != "agentctl.embed.task_memory":
            raise
        return None

    personal = workspace.chat.personal
    state = personal.state()
    if getattr(workspace, "temporary", False) or state["temporary"] or state["paused"]:
        return None

    def authorized():
        workspace.check()
        state = personal.state()
        if (
            state["temporary"]
            or state["paused"]
            or personal.key() != "personal:" + workspace.actor
        ):
            raise PermissionError("memory_access_unavailable")
        return state

    def version():
        state = authorized()
        # Project removal and source revocation need not change Personal.version.
        projects = {m["project"] for m in state["items"] if m["kind"] == "relationship"}
        bindings = (
            {
                g["id"]: (g["name"], sorted(s["id"] for s in g["sources"]))
                for g in personal.groups()
                if g["id"] in projects
            }
            if projects
            else {}
        )
        return cache_key(workspace.actor, state["version"], bindings)

    async def recall(query):
        if query.tenant_id != TENANT or query.actor_user_id != workspace.actor:
            raise PermissionError("memory_access_unavailable")
        state = authorized()
        groups = personal.groups()
        for text in reversed((query.objective, *query.updates)):
            matches = _projects(groups, text)
            if matches:
                break
        if len(matches) != 1 or not _safe(matches[0]["name"]):
            return []
        group = matches[0]
        clues = []
        for row in _rows(personal, state, group):
            expires = row.get("expires")
            until = None
            if expires:
                until = datetime.combine(
                    date.fromisoformat(expires), time.max, BUSINESS_TZ
                ).timestamp()
            clues.append(
                MemoryClue(
                    topic=row["id"],
                    revision=max(1, state["version"]),
                    kind="relation",
                    summary=f"{group['name']} · {row['text']}",
                    expires_at=until,
                )
            )
        return clues

    return TaskMemory(version=version, recall=recall)
