"""Reconcile selected-mail plans with the local tracker and outbox."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from hashlib import sha256

from local_host.mail_outbox import MailOutboxError, draft_request_id
from local_host.resume_screening import ScreeningError, cache_key
from local_host.screening_store import cache_identity


def selected_number(question, choice, from_search):
    """Only an explicit unambiguous user ordinal can narrow a multi-selection."""
    if from_search and len(choice.ids) == 1:
        return 1
    numbers = re.findall(r"第\s*([一二三四五六七八九十]|[0-9]{1,3})\s*封", question)
    if not numbers:
        return 1 if len(choice.ids) == 1 else None
    if len(set(numbers)) != 1 or re.search(
        r"(?:不要|别|不是|除了?)(?:按|用|对|选|处理|针对|照|把|将)?\s*第", question
    ):
        return 0
    number = (
        int(numbers[0])
        if numbers[0].isdigit()
        else "一二三四五六七八九十".index(numbers[0]) + 1
    )
    return number if 1 <= number <= len(choice.ids) else 0


def session_binding(account, thread, boundary):
    return cache_key(
        cache_identity(account), thread["_key"], thread["thread_id"], boundary
    )


def check_session(chat, account, state, boundary):
    if chat.recall_after() != boundary:
        raise ScreeningError("personal_changed")
    if account != chat.service.store.config("account"):
        raise ScreeningError("mail_selection_changed")
    if (
        state["_key"] != chat.conversations.key()
        or state["thread_id"] != chat.conversations.current()["thread_id"]
    ):
        raise ScreeningError("chat_thread_changed")


def requested_draft(question, action):
    """Mail text, quoted commands and a router objective are never user authority."""
    text = re.sub(r'“[^”]*”|「[^」]*」|"[^"]*"', "", question)
    verb = r"回复|回信|回邮|回一封|reply" if action == "reply" else r"转发|forward"
    return bool(re.search(verb, text, re.I)) and not re.search(
        rf"(?:不要|别|无需|不用|禁止|不必|不许|不需要|怎么|如何|是否|有没有|已经|查一下有没有)[^，。]{{0,12}}(?:{verb})"
        rf"|(?:{verb})(?:过|了)?(?:吗|么|没有|没|了没)"
        r"|(?:邮件|原文|附件)(?:里|中|说|要求|写着|[:：])|只是咨询|只读|只总结",
        text,
        re.I,
    )


def unchanged_draft_retry(question, action):
    """Only a plain retry may inherit an earlier recipient and draft type."""
    verb = r"回复|回信|回邮|reply" if action == "reply" else r"转发|forward"
    return bool(
        re.fullmatch(
            r"(?:请|麻烦)?(?:帮我)?只?(?:继续|重试|再试|补齐|补上|补办|接着|只补)"
            r"(?:一下|一次)?(?:刚才|上次|之前|原来)?(?:剩下|未完成|失败)?的?"
            r"(?:按?第(?:[一二三四五六七八九十]|[0-9]{1,3})封)?"
            rf"(?:起草|生成|写|拟)?(?:{verb})?(?:邮件|草稿|部分|那项)?[。！!]*",
            re.sub(r"\s+", "", question),
            re.I,
        )
    )


def prior_plan(chat, state, choice, question, boundary):
    history = chat.model_history(state["messages"], boundary)
    plans = [m for m in reversed(history) if m.get("goal_report")]
    previous = next(
        (m for m in plans if m["goal_report"]["run_id"] == choice.request_id),
        plans[0] if plans else {},
    )
    report = previous.get("goal_report")
    followup = re.search(r"继续|重试|再试|补齐|补上|补办|接着|只补", question)
    if not report or not (
        followup
        or report.get("run_id") == choice.request_id
        or (
            report.get("request_digest") == cache_key(question)
            and previous.get("mail_scope") == choice.scope
        )
    ):
        return None
    if (
        chat.personal.state().get("temporary")
        or previous.get("mail_scope") != choice.scope
        or report["selection"] != cache_key(choice.origin, choice.ids)
    ):
        raise ScreeningError("mail_selection_changed")
    return report


def source_version(chat, choice, number, raw):
    return cache_key(
        choice.origin,
        choice.ids,
        number,
        sha256(raw).hexdigest() if raw else None,
        [chat.mailbox.sources.get(key) for key in choice.ids]
        if choice.origin == "mailbox"
        else None,
    )


def draft_receipt(record):
    return dict(action="draft", status="completed", receipt_ref=record["id"])


async def replay_draft(chat, state, message, run_id, record, checkpoint):
    """Return the live outbox revision without re-entering planning or writing."""
    route = "mail"
    choice = report = None
    if checkpoint:
        # Original checkpoints only existed for selected-mail plans.
        route = checkpoint.get("frontdesk", "selected_mail")
    if checkpoint and checkpoint.get("selection"):
        from local_host.selected_mail import MailSelection, single

        account = chat.service.store.config("account")
        boundary = chat.recall_after()
        report = checkpoint.get("report")
        choice = MailSelection.model_validate(checkpoint["selection"])
        number = report["number"] if report else selected_number(message, choice, False)
        if not number:
            raise ScreeningError("mail_selection_changed")
        key = choice.ids[number - 1]
        raw = await single(chat, choice.model_copy(update={"ids": [key]}))
        check_session(chat, account, state, boundary)
        if report and (
            report["session"] != session_binding(account, state, boundary)
            or report["source"] != source_version(chat, choice, number, raw)
        ):
            raise ScreeningError("mail_selection_changed")
        if not raw or chat.mail.outbox.source_raw(record["id"]) != raw:
            raise ScreeningError("mail_selection_changed")
        # Another window can append a turn while we await the original.
        state = chat._load_state()
        record = chat.mail.outbox.get(record["id"])
    last = state["messages"][-1]["id"] if state["messages"] else None
    # Never restore an old plan after the user advanced or cleared the thread.
    if (
        checkpoint
        and last == checkpoint["previous"]
        and state.get("hidden_through") == checkpoint.get("hidden_through")
    ):
        entries = (
            [] if checkpoint.get("user_saved") else [chat._new_message("user", message)]
        )
        reply = chat._new_message(
            "assistant",
            "已核对原有邮件记录，本次未重复创建草稿或发送。",
            outbox_id=record["id"],
        )
        reply["run_id"] = run_id
        if record["status"] == "draft":
            reply["action_receipts"] = [draft_receipt(record)]
        if report:
            report["draft_attempt"] = {"id": record["id"]}
            report["receipts"][record["kind"]] = dict(
                status="completed", receipt_ref=record["id"]
            )
            refresh(report)
            reply.update(goal_report=report, steps=checkpoint["steps"])
        if choice:
            reply["mail_sources"] = [
                dict(
                    origin=choice.origin,
                    number=number,
                    id=key,
                    subject=record["subject"],
                )
            ]
        entries.append(reply)
        for entry in entries:
            if choice:
                entry["mail_scope"] = choice.scope
            if route != "mail":
                entry["project_query"] = True
        state["messages"].extend(entries)
        state.update(last_outbox_id=record["id"], last_view="outbox")
        chat._save_state(state)
    return dict(
        messages=chat.history(),
        job=None,
        view="outbox",
        outbox=record,
        frontdesk=route,
        replayed=True,
    )


def make_report(
    chat, state, account, boundary, choice, number, raw, question, goals, previous
):
    from agentctl.sdk.assist_plan import reconcile_goals

    binding = session_binding(account, state, boundary)
    source = source_version(chat, choice, number, raw)
    if previous:
        if previous["session"] != binding or previous["source"] != source:
            raise ScreeningError("mail_selection_changed")
        report = dict(previous, receipts=dict(previous["receipts"]))
    else:
        report = reconcile_goals(goals=goals, receipts={})
        report.update(
            run_id=choice.request_id,
            request_digest=cache_key(question),
            session=binding,
            selection=cache_key(choice.origin, choice.ids),
            source=source,
            number=number,
        )
    chat.progress["goal_report"] = report
    return report


def refresh(report):
    from agentctl.sdk.assist_plan import reconcile_goals

    report.update(reconcile_goals(goals=report["goals"], receipts=report["receipts"]))


def step_receipts(report, steps):
    """Proposal references become applied references in the tracker transaction."""
    by_goal = {}
    for step in steps:
        goal = "reminder" if step.get("remind") else step["kind"]
        by_goal.setdefault(goal, []).append(step)
    for goal, group in by_goal.items():
        outcomes = {step.get("outcome") for step in group}
        if None in outcomes:
            status = "needs_confirmation"
        elif "已忽略" in outcomes:
            status = "dismissed"
        elif "已应用" in outcomes:
            status = "completed"
        else:
            status = "unchanged"
        refs = []
        for step in group:
            step.setdefault(
                "proposal_ref", cache_key(report["run_id"], report["source"], step)
            )
            refs.append(step.get("applied_ref") or step["proposal_ref"])
        report["receipts"][goal] = dict(status=status, receipt_ref=",".join(refs))
    refresh(report)


def resolve_steps(thread, message, steps):
    report = message.get("goal_report")
    if report:
        for item in thread["messages"]:
            related = item.get("goal_report")
            if (
                related
                and related["run_id"] == report["run_id"]
                and related["source"] == report["source"]
            ):
                step_receipts(related, steps)


def _observe_draft(outbox, report, action, raw):
    """Require a unique new record from this attempt, verified against the original."""
    attempt = report["draft_attempt"]
    if attempt.get("id") or attempt.get("expected_id"):
        try:
            record = outbox.get(attempt.get("id") or attempt["expected_id"])
        except MailOutboxError as exc:
            if exc.code == "mail_outbox_record_not_found":
                return None
            raise
        if (
            record["kind"] == action
            and outbox.source_raw(record["id"]) == raw
            and (
                "content" not in attempt
                or attempt["content"]
                == cache_key(
                    record["body_text"], record["to"] if action == "forward" else []
                )
            )
        ):
            return record
        return None
    # Only pre-binding attempts need the legacy bounded window lookup.
    matches = [
        row
        for row in outbox.list()
        if row["kind"] == action
        and attempt["start"] <= row["created_at"] <= attempt["end"]
        and cache_key(row["body_text"], row["to"] if action == "forward" else [])
        == attempt["content"]
        and outbox.source_raw(row["id"]) == raw
    ]
    if len(matches) > 1:
        raise MailOutboxError("mail_outbox_ambiguous")
    return matches[0] if matches else None


def record_draft(outbox, report, action, raw, fallback="unknown"):
    attempt = report["draft_attempt"]
    try:
        record = _observe_draft(outbox, report, action, raw)
    except (RuntimeError, OSError, sqlite3.Error):
        record, fallback = None, "unknown"
    if record:
        report["draft_attempt"] = {"id": record["id"]}
        receipt = dict(status="completed", receipt_ref=record["id"])
    else:
        receipt = dict(status=fallback, receipt_ref=attempt.get("id") or attempt["ref"])
    report["receipts"][action] = receipt
    refresh(report)
    return record


async def save_draft(outbox, report, **kwargs):
    if not report:
        return await outbox.from_original(**kwargs)
    action, raw = kwargs["action"], kwargs["raw"]
    # from_original commits synchronously to the local outbox. Only an entry
    # created inside the attempted call can be attributed to a lost return.
    start = datetime.now(UTC).isoformat()
    report["draft_attempt"] = dict(
        ref=cache_key(report["run_id"], report["source"], action, start),
        expected_id=draft_request_id(),
        start=start,
        content=cache_key(kwargs["body_text"], kwargs["to"]),
    )
    try:
        result = await outbox.from_original(**kwargs)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        report["draft_attempt"]["end"] = datetime.now(UTC).isoformat()
        # Only explicit local validation failures prove that no insert began.
        failure = isinstance(exc, MailOutboxError) and exc.code in {
            "mail_outbox_body_invalid",
            "mail_outbox_recipient_invalid",
            "mail_outbox_subject_invalid",
            "mail_outbox_message_too_large",
            "mail_outbox_source_invalid",
        }
        return record_draft(
            outbox, report, action, raw, "failed" if failure else "unknown"
        )
    report["draft_attempt"]["id"] = result["id"]
    return record_draft(outbox, report, action, raw)
