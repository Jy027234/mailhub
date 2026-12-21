"""Opt-in, single-process tracking for the personal mailbox, isolated from platform projects."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from email.parser import BytesHeaderParser
from email.policy import default
from email.utils import parsedate_to_datetime
from typing import Any
from uuid import uuid4

from mailhub.connectors.imap_inventory import ImapInventoryError, MessageHeader
from mailhub.mime import MAX_MESSAGE_BYTES
from mailhub.projects import BUSINESS_TZ

from local_host.screening_store import cache_identity
from local_host.ai import GatewayError, call_structured_model
from local_host.dlp import evaluate_text
from local_host.project_discovery import (
    PRIVATE,
    PROMPT,
    apply_update,
    clean_parts,
    context,
    parse_project_mail,
    render_report,
    skip_header,
    validate,
)
from local_host.project_store import ProjectError
from local_host.resume_screening import ScreeningService, cache_key
from local_host.screening_mail import (
    _cache_raw,
    _cached_raw,
    _parsed_cache_key,
    _raw_cache_key,
)

log = logging.getLogger(__name__)
INTERVAL = 300
LIMIT = 24
SENT_NAMES = {
    "sent",
    "sent items",
    "sent messages",
    "已发送",
    "已发送邮件",
    "已发邮件",
    "发件备份",
    "已寄出",
    "已发信",
}


def discovery_key(account: dict[str, Any]) -> str:
    return "project-discovery:" + cache_key(
        account["email_address"].casefold(),
        account["imap_host"].casefold(),
        account["imap_port"],
        account.get("workspace_ref") or account["credential_ref"],
    )


def folders(account: dict[str, Any]) -> dict[str, str]:
    result = {}
    for f in account.get("folders", []):
        name = f.get("name", f["folder_ref"]).casefold().strip('"')
        if name == "inbox" or f["folder_ref"].lower().strip('"') == "inbox":
            result[f["folder_ref"]] = "收件"
        elif name in SENT_NAMES:
            result[f["folder_ref"]] = "已发送"
    return result


def now() -> str:
    return datetime.now(BUSINESS_TZ).isoformat(timespec="seconds")


def project_snapshot(groups: list[dict[str, Any]]) -> str:
    return cache_key(sorted((g["id"], g["name"], len(g["sources"])) for g in groups))


def analysis_payload(source, groups, parts, linked):
    projects = context(groups, parts, linked)
    payload = dict(
        sent=source["at"],
        direction=source["direction"],
        projects=projects,
        thread=sorted(linked),
        parts=parts,
    )
    while (
        projects
        and len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) > 23500
    ):
        projects.pop()
    return payload


def manual_group(key: str, name: str, stamp: str) -> dict[str, Any]:
    return dict(
        id=cache_key("manual", key, name)[:12],
        name=name,
        category="项目",
        latest=stamp[:10],
        last_at=stamp,
        status="手动归档",
        summary="",
        detail="",
        action="",
        sources=[],
        tasks=[],
    )


class ProjectTracker:
    def __init__(self, workspace: ScreeningService):
        self.workspace = workspace
        self.data = workspace.store
        self.task: asyncio.Task[None] | None = None
        self.timer: asyncio.Task[None] | None = None
        self.live_key = ""
        self.live: dict[str, Any] = {}

    def initialize(self) -> None:
        self.timer = asyncio.create_task(self._schedule())

    async def close(self) -> None:
        tasks = [t for t in (self.timer, self.task) if t and not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def account(self) -> dict[str, Any]:
        account = self.data.config("account") or {}
        return account if account.get("credential_ref") else {}

    def scope(self) -> str:
        account = self.account()
        return discovery_key(account).split(":")[1][:16] if account else ""

    def current(self) -> tuple[dict[str, Any], dict[str, Any]]:
        account = self.account()
        if not account:
            return {}, {}
        key = discovery_key(account)
        if key == self.live_key:
            return account, self.live
        return account, self.data.config(key) or {}

    def dashboard(self) -> dict[str, Any]:
        account, state = self.current()
        if not account:
            return {}
        stats = state.get("tracking", {})
        view = {
            "enabled": stats.get("enabled", False),
            "running": discovery_key(account) == self.live_key,
            "last_sync": stats.get("last_sync"),
            "error": stats.get("error"),
            "remaining": stats.get("remaining", 0),
            "retry": len(state.get("failures", {})),
            "excluded": stats.get("excluded", 0),
            "oversize": stats.get("oversize", 0),
            "duplicates": stats.get("duplicates", 0),
            "interval": INTERVAL // 60,
            "folders": list(folders(account).values()),
            "scope": discovery_key(account).split(":")[1][:16],
        }
        result: dict[str, Any] = {"tracking": view}
        if state:
            result["discovery"] = render_report(state)
            if state.get("assignments"):
                result["discovery"]["assignments"] = [
                    dict(
                        id=sid,
                        token=entry["token"],
                        subject=entry["source"]["subject"],
                        date=entry["source"]["date"],
                        project=entry["name"],
                    )
                    for sid, entry in reversed(state["assignments"].items())
                ]
        return result

    def upgrade(self, account: dict[str, Any], state: dict[str, Any]) -> None:
        if "tracking" in state:
            return
        if state:
            self.data.set_config("archive:" + discovery_key(account), state)
        report = state.setdefault("report", {"title": "邮箱项目汇总", "groups": []})
        state.setdefault("sources", {})
        state.update(
            tracking=dict(
                enabled=False, folders={}, excluded=0, duplicates=0, remaining=0
            ),
            ids={},
            failures={},
            review=[],
        )
        report.update(
            events=[],
            model=self.workspace.model_settings("projects").ai_gateway_model,
            limits="仅分析服务器可见范围。已排除识别出的招聘、敏感及非业务邮件。模型根据脱敏节选更新进展和待办，附件可能未完整解析，重要结论请核对原件。",
        )
        for group in report["groups"]:
            gid = cache_key("group", group["name"])[:12]
            group.update(id=gid, tasks=[])
            for src in group["sources"]:
                ref = state["sources"][src["id"]]
                book = state["tracking"]["folders"].setdefault(
                    ref["folder"],
                    dict(validity=ref["validity"], seen=[], total=0, visible=0),
                )
                if ref["validity"] == book["validity"]:
                    book["seen"].append(ref["uid"])
                cached = (
                    self.data.cached(_parsed_cache_key(cache_identity(account), **ref))
                    or {}
                )
                if cached.get("message_id"):
                    mid = cache_key(cached["message_id"])
                    state["ids"][mid] = gid
                    state.setdefault("message_keys", {})[src["id"]] = mid
                try:
                    stamp = parsedate_to_datetime(cached["date"]).astimezone(
                        BUSINESS_TZ
                    )
                except (TypeError, ValueError, KeyError, OverflowError):
                    stamp = datetime.fromisoformat(
                        group["latest"][:5] + src["date"]
                    ).replace(tzinfo=BUSINESS_TZ)
                src["at"] = stamp.isoformat(timespec="seconds")
            group["last_at"] = max(s["at"] for s in group["sources"])
            if group.get("action"):
                group["tasks"].append(
                    dict(
                        id=cache_key("seed", gid)[:12],
                        text=group["action"],
                        done=False,
                        estimated=False,
                        due=None,
                        source=group["sources"][0]["id"],
                    )
                )
        if report["groups"]:
            report["start"] = min(
                s["at"][:10] for g in report["groups"] for s in g["sources"]
            )

    def _require(self, scope: str) -> tuple[dict[str, Any], dict[str, Any]]:
        account, state = self.current()
        if not account or discovery_key(account).split(":")[1][:16] != scope:
            raise ProjectError("project_account_changed")
        return account, state

    def message_key(
        self,
        account: dict[str, Any],
        state: dict[str, Any],
        sid: str,
        ref: dict[str, Any],
    ) -> str | None:
        """Recover the thread key for a manual import or a pre-index review item."""
        known = state.get("message_keys", {}).get(sid)
        if known:
            return known
        identity = cache_identity(account)
        parsed = self.data.cached(_parsed_cache_key(identity, **ref))
        if parsed and parsed.get("message_id"):
            return cache_key(parsed["message_id"])
        raw = _cached_raw(self.workspace, _raw_cache_key(identity, **ref))
        if not raw:
            raise ProjectError("project_source_unavailable", 409)
        mid = BytesHeaderParser(policy=default).parsebytes(raw).get("message-id")
        if mid:
            return cache_key(str(mid))
        if parsed:
            parts, _ = clean_parts(parsed)
            return cache_key([parsed["date"], parts])
        # A legacy original without a Message-ID cannot be a reply-chain anchor.
        return None

    def assign(
        self, scope: str, sid: str, action: str, project: str, name: str, token: str
    ) -> None:
        account, state = self._require(scope)
        if self.live_key:
            raise ProjectError("project_sync_active")
        if (bool(project), bool(name), bool(token)) != (
            action == "existing",
            action == "new",
            action == "undo",
        ):
            raise ProjectError("project_assignment_invalid", 422)
        ref = state.get("sources", {}).get(sid)
        if not ref or ref["folder"] not in {
            f["folder_ref"] for f in account["folders"]
        }:
            raise ProjectError("project_source_unavailable", 404)
        groups = state["report"]["groups"]
        queue = state.get("review", [])
        prior = state.setdefault("assignments", {})
        mid = self.message_key(account, state, sid, ref)
        current = state.get("ids", {}).get(mid, "")
        if action == "undo":
            entry = prior.get(sid)
            if (
                not entry
                or entry["token"] != token
                or (mid and current != entry["project"])
            ):
                raise ProjectError("project_revision_conflict")
            if entry["project"]:
                group = next((g for g in groups if g["id"] == entry["project"]), None)
                if not group or not any(s["id"] == sid for s in group["sources"]):
                    raise ProjectError("project_revision_conflict")
                group["sources"] = [s for s in group["sources"] if s["id"] != sid]
                if group["sources"]:
                    group["latest"] = group["sources"][0]["at"][:10]
                else:
                    groups.remove(group)
            queue.append(entry["source"])
            del prior[sid]
            project = ""
        else:
            source = next((s for s in queue if s["id"] == sid), None)
            if (
                not source
                or sid in prior
                or current
                or any(s["id"] == sid for g in groups for s in g["sources"])
            ):
                raise ProjectError("project_revision_conflict")
            group = None
            if action == "new":
                if not name or PRIVATE.search(name) or evaluate_text(name).categories:
                    raise ProjectError("project_name_invalid", 422)
                if any(g["name"].casefold() == name.casefold() for g in groups):
                    raise ProjectError("project_name_taken")
                group = manual_group(discovery_key(account), name, source["at"])
                groups.append(group)
                project = group["id"]
            elif action == "existing":
                group = next((g for g in groups if g["id"] == project), None)
                if not group:
                    raise ProjectError("project_revision_conflict")
                name = group["name"]
            elif action != "ignore":
                raise ProjectError("project_assignment_invalid", 422)
            if group:
                group["sources"].append({**source, "label": "手动归档"})
                group["sources"].sort(key=lambda s: s["at"], reverse=True)
                group["latest"] = group["sources"][0]["at"][:10]
            prior[sid] = dict(
                source=source, project=project, name=name, token=uuid4().hex
            )
            queue.remove(source)
        if mid:
            state.setdefault("message_keys", {})[sid] = mid
            state["ids"][mid] = project
        state.get("reconsider", {}).pop(sid, None)
        self.data.set_config(discovery_key(account), state)

    async def configure(self, scope: str, enabled: bool) -> None:
        account, state = self._require(scope)
        if enabled:
            if not self.workspace.model_settings("projects").ai_gateway_enabled:
                raise ProjectError("model_gateway_unconfigured")
            if "收件" not in folders(account).values():
                raise ProjectError("project_inbox_required")
            self.upgrade(account, state)
            state["tracking"]["enabled"] = True
            self.data.set_config(discovery_key(account), state)
            if not self.live_key:
                self.start(scope)
        elif state.get("tracking"):
            state["tracking"]["enabled"] = False
            self.data.set_config(discovery_key(account), state)
            if self.live_key == discovery_key(account) and self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
                self.live_key, self.live = "", {}

    def start(self, scope: str) -> None:
        account, state = self._require(scope)
        if self.live_key:
            raise ProjectError("project_sync_active")
        if "tracking" not in state:
            raise ProjectError("project_tracking_required")
        self.live_key, self.live = discovery_key(account), state
        self.task = asyncio.create_task(self._run(account, state))

    async def _schedule(self) -> None:
        while True:
            try:
                account, state = self.current()
                if (
                    account
                    and state.get("tracking", {}).get("enabled")
                    and not self.live_key
                ):
                    self.start(discovery_key(account).split(":")[1][:16])
            except Exception as exc:
                log.warning("Project tracking check failed (%s)", type(exc).__name__)
            await asyncio.sleep(INTERVAL)

    def _check(self, key: str) -> None:
        current = self.account()
        if not current or discovery_key(current) != key:
            raise ProjectError("project_account_changed")

    async def _run(self, account: dict[str, Any], state: dict[str, Any]) -> None:
        stats = state["tracking"]
        key = discovery_key(account)
        try:
            stats["error"] = None
            if not self.workspace.model_settings("projects").ai_gateway_enabled:
                raise ProjectError("model_gateway_unconfigured")
            reader = self.workspace.reader(account)
            cred = self.workspace.credential(account)
            pending = []
            missing = 0
            backlog = 0
            for folder, direction in folders(account).items():
                self._check(key)
                book = stats["folders"].get(folder, {})
                previous = set(book.get("seen", []))
                page = await asyncio.to_thread(
                    reader.read_new_headers,
                    cred,
                    folder,
                    validity=book.get("validity"),
                    registered=previous,
                )
                if book.get("validity") != page.validity:
                    previous.clear()
                book = dict(
                    validity=page.validity,
                    seen=list(previous),
                    total=page.total,
                    visible=page.visible,
                )
                stats["folders"][folder] = book
                if page.total > page.visible:
                    stats["coverage_gap"] = True
                missing += page.missing
                backlog += page.remaining
                for h in page.headers:
                    ref = dict(folder=folder, validity=page.validity, uid=h.uid)
                    sid = str(int(cache_key(key, ref)[:13], 16))
                    if skip_header(h.subject, h.from_address or ""):
                        stats["excluded"] += 1
                    elif sid in state["sources"] or (
                        h.message_id and cache_key(h.message_id) in state["ids"]
                    ):
                        stats["duplicates"] += 1
                    elif h.size_bytes and h.size_bytes > MAX_MESSAGE_BYTES:
                        stats["oversize"] = stats.get("oversize", 0) + 1
                    else:
                        pending.append((h, direction, ref, sid))
                        continue
                    book["seen"].append(h.uid)
            # Always make room for fresh mail if the server opens a large historical window.
            pending.sort(key=lambda row: row[0].date or datetime.now(BUSINESS_TZ))
            if len(pending) > LIMIT:
                pending = pending[-LIMIT:] + pending[:-LIMIT]
            # Never let an unreadable old message block a new one.
            pending.sort(key=lambda row: row[3] in state["failures"])
            stats["remaining"] = backlog + missing + len(pending)
            if missing:
                stats["error"] = "imap_inventory_failed"
            self.data.set_config(key, state)
            for h, direction, ref, sid in pending[:LIMIT]:
                self._check(key)
                try:
                    await self._process(
                        account, state, h, direction, ref, sid, reader, cred
                    )
                except (
                    GatewayError,
                    ImapInventoryError,
                    ValueError,
                    TypeError,
                    LookupError,
                ) as exc:
                    state["failures"][sid] = getattr(
                        exc, "code", "project_analysis_failed"
                    )
                    stats["error"] = state["failures"][sid]
                    if isinstance(exc, GatewayError) or getattr(exc, "code", "") in (
                        "imap_provider_unavailable",
                        "imap_auth_failed",
                    ):
                        break
                else:
                    stats["folders"][ref["folder"]]["seen"].append(h.uid)
                    state["failures"].pop(sid, None)
                    stats["remaining"] -= 1
                self.data.set_config(key, state)
                await asyncio.sleep(0)
            if not stats["remaining"] and not stats.get("error"):
                await self._reconsider(account, state)
            stats["last_sync"] = now()
        except (ProjectError, ImapInventoryError) as exc:
            stats["error"] = exc.code
        except Exception as exc:
            log.warning("Project tracking failed (%s)", type(exc).__name__)
            stats["error"] = "project_sync_failed"
        finally:
            self.live_key, self.live = "", {}
            self.data.set_config(key, state)

    async def _reconsider(self, account, state):
        """Give an unresolved mail one second look once newer project evidence exists."""
        pending = state.get("reconsider", {})
        if not pending:
            return
        key = discovery_key(account)
        groups = state["report"]["groups"]
        snapshot = project_snapshot(groups)
        budget = 3
        for source in list(state["review"]):
            sid = source["id"]
            if sid not in pending or pending[sid]["snapshot"] == snapshot:
                continue
            self._check(key)
            mid = state["message_keys"].get(sid)
            ref = state["sources"].get(sid)
            plan = pending.pop(sid)
            if (
                not mid
                or not ref
                or state["ids"].get(mid) != ""
                or sid in state.get("assignments", {})
                or ref["folder"] not in folders(account)
                or state["tracking"]["folders"].get(ref["folder"], {}).get("validity")
                != ref["validity"]
            ):
                continue
            linked = {state["ids"][r] for r in plan["refs"] if state["ids"].get(r)}
            if len(linked) > 1:
                continue
            parsed = self.data.cached(_parsed_cache_key(cache_identity(account), **ref))
            if not parsed:
                raw = await asyncio.to_thread(
                    _cached_raw,
                    self.workspace,
                    _raw_cache_key(cache_identity(account), **ref),
                )
                if not raw:
                    continue
                parsed, _, _, auto = await asyncio.to_thread(
                    parse_project_mail, raw, self.workspace, cache_identity(account)
                )
                self._check(key)
                if auto:
                    continue
                self.data.cache(
                    _parsed_cache_key(cache_identity(account), **ref), parsed
                )
            parts, _ = clean_parts(parsed)
            if not any(parts[1:]):
                continue
            payload = analysis_payload(source, groups, parts, linked)
            if not payload["projects"]:
                continue
            budget -= 1
            model = self.workspace.model_settings("projects")
            try:
                answer = await call_structured_model(
                    model,
                    system_prompt=PROMPT
                    + "\n这是有新增证据后的复核。仅允许 existing 或 review。核对原件后才归入已有项目，不新建、不关闭待办。",
                    payload=payload,
                    max_tokens=3500,
                )
                self._check(key)
                result = validate(answer, parts)
                if (
                    result.decision == "existing"
                    and result.project in {p["id"] for p in payload["projects"]}
                    and not any(t.done for t in result.todos)
                ):
                    target = apply_update(groups, result, source, linked)
                    if target:
                        state["ids"][mid] = target
                        source["model"] = model.ai_gateway_model
                        state["review"].remove(source)
            except GatewayError as exc:
                state["tracking"]["error"] = exc.code
                return
            except ValueError:
                # Invalid evidence stays in manual review; never bill a third pass.
                pass
            if not budget:
                break

    async def _process(
        self,
        account: dict[str, Any],
        state: dict[str, Any],
        h: MessageHeader,
        direction: str,
        ref: dict[str, Any],
        sid: str,
        reader: Any,
        cred: dict[str, str],
    ) -> None:
        stats = state["tracking"]
        if h.message_id and cache_key(h.message_id) in state["ids"]:
            stats["duplicates"] += 1
            return
        raw = await asyncio.to_thread(
            _cached_raw, self.workspace, _raw_cache_key(cache_identity(account), **ref)
        )
        if raw is None:
            raw = await asyncio.to_thread(
                reader.fetch_by_uid,
                cred,
                ref["folder"],
                ref["validity"],
                h.uid,
                max_bytes=MAX_MESSAGE_BYTES,
            )
        if not raw or len(raw) > MAX_MESSAGE_BYTES:
            raise ImapInventoryError("imap_message_not_returned")
        self._check(discovery_key(account))
        parsed, _, refs, auto = await asyncio.to_thread(
            parse_project_mail, raw, self.workspace, cache_identity(account)
        )
        self._check(discovery_key(account))
        parts, partial = clean_parts(parsed)
        if auto or not parts or skip_header(parsed["subject"], parsed["sender"]):
            stats["excluded"] += 1
            return
        mid = cache_key(parsed["message_id"] or h.message_id or [parsed["date"], parts])
        if mid in state["ids"]:
            stats["duplicates"] += 1
            return
        stamp = (h.date or datetime.now(BUSINESS_TZ)).astimezone(BUSINESS_TZ)
        source = dict(
            id=sid,
            date=stamp.strftime("%m-%d %H:%M"),
            at=stamp.isoformat(timespec="seconds"),
            subject=h.subject[:350],
            direction=direction,
            label="",
            partial=partial,
        )
        linked = {state["ids"][r] for r in refs if state["ids"].get(r)}
        groups = state["report"]["groups"]
        assigned = None
        cached = False

        def cache_source() -> None:
            nonlocal cached
            if cached:
                return
            if account != self.account():
                raise ProjectError("project_account_changed")
            identity = cache_identity(account)
            _cache_raw(self.workspace, _raw_cache_key(identity, **ref), raw)
            self.data.cache(_parsed_cache_key(identity, **ref), parsed)
            cached = True

        if len(linked) <= 1 and any(parts[1:]):
            self._check(discovery_key(account))
            payload = analysis_payload(source, groups, parts, linked)
            projects = payload["projects"]
            model = self.workspace.model_settings("projects")
            answer = await call_structured_model(
                model,
                system_prompt=PROMPT,
                payload=payload,
                max_tokens=3500,
            )
            self._check(discovery_key(account))
            try:
                result = validate(answer, parts)
                state["report"]["model"] = model.ai_gateway_model
                source["model"] = model.ai_gateway_model
                if result.decision == "ignore" and not linked:
                    stats["excluded"] += 1
                    return
                if result.decision == "new" or (
                    result.decision == "existing"
                    and result.project in {g["id"] for g in projects}
                ):
                    cache_source()
                    assigned = apply_update(groups, result, source, linked)
            except ValueError:
                # A second ungrounded response must not create a recurring model bill.
                if state["failures"].get(sid) != "project_analysis_failed":
                    raise
                source.pop("progress", None)
                source.pop("quote", None)
                source["label"] = "分析依据待核对"
        if not assigned:
            cache_source()
            source["label"] = source["label"] or "项目归属待核对"
            state["review"].append(source)
            if source["label"] == "项目归属待核对" and source.get("model"):
                state.setdefault("reconsider", {})[sid] = dict(
                    snapshot=project_snapshot(groups), refs=refs
                )
        state["sources"][sid] = ref
        state.setdefault("message_keys", {})[sid] = mid
        state["ids"][mid] = assigned or ""

    def edit_task(self, scope: str, task_id: str, done: bool, due: str | None) -> None:
        account, state = self._require(scope)
        for group in state.get("report", {}).get("groups", []):
            for item in group.get("tasks", []):
                if item["id"] == task_id:
                    if due != item.get("due"):
                        item.update(due=due, estimated=False, manual_date=True)
                        item.pop("date_source", None)
                    if item["done"] != done:
                        item.update(done=done)
                        item.pop("closed_by", None)
                        item.pop("completion", None)
                        if not done:
                            # A backfill predating this manual reopen cannot close it.
                            item["reopened_at"] = now()
                    self.data.set_config(discovery_key(account), state)
                    return
        raise ProjectError("project_task_not_found", 404)

    def event(
        self,
        scope: str,
        event_id: str | None,
        day: str,
        title: str,
        clock: str,
        remove: bool,
        remind: bool | None = None,
    ) -> None:
        account, state = self._require(scope)
        if "tracking" not in state:
            self.upgrade(account, state)
        events = state["report"]["events"]
        event = next((e for e in events if e["id"] == event_id), None)
        if not event and (event_id or remove):
            raise ProjectError("project_event_not_found", 404)
        if remove:
            events.remove(event)
            state.get("event_sources", {}).pop(event_id, None)
        else:
            if remind is None:
                remind = bool(event and event.get("remind"))
            if remind and not clock:
                raise ProjectError("project_reminder_time_required", 422)
            if not event:
                event = dict(id=uuid4().hex)
                events.append(event)
            event.update(day=day, title=title, clock=clock)
            if remind:
                event["remind"] = True
            else:
                event.pop("remind", None)
        self.data.set_config(discovery_key(account), state)
