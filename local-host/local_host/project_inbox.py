"""One opt-in, read-only project inbox per local installation."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from email.errors import MessageError
from email.utils import parsedate_to_datetime
from typing import Any

from mailhub.connectors.endpoints import imap_endpoint
from mailhub.connectors.imap_inventory import ImapInventoryError
from mailhub.mime import MAX_MESSAGE_BYTES
from mailhub.projects import (
    AGENT_PROMPT,
    BUSINESS_TZ,
    SENSITIVE,
    Period,
    ProjectSpec,
    build_report,
    evidence_parts,
    match_projects,
    validate_changes,
)

from local_host.ai import GatewayError, call_structured_model
from local_host.dlp import evaluate_text
from local_host.project_discovery import parse_project_mail
from local_host.project_store import ProjectError, ProjectStore
from local_host.project_tracking import ProjectTracker
from local_host.resume_screening import SUBJECT, TENANT, ScreeningService, cache_key

ACCOUNT = "project_inbox"
AGENT = "mailhub-project-reader"
logger = logging.getLogger(__name__)


class ProjectInbox:
    def __init__(self, workspace: ScreeningService) -> None:
        self.workspace = workspace
        self.data = workspace.store
        self.store = ProjectStore(self.data)
        self.tracker = ProjectTracker(workspace)
        self.task: asyncio.Task[None] | None = None
        self.timer: asyncio.Task[None] | None = None
        self.connecting = False

    def initialize(self) -> None:
        self.store.initialize()
        self.tracker.initialize()
        self.timer = asyncio.create_task(self._schedule())

    async def close(self) -> None:
        await self.tracker.close()
        tasks = [task for task in (self.timer, self.task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def active(self) -> bool:
        return self.connecting or (self.task is not None and not self.task.done())

    def require_idle(self) -> None:
        if self.active():
            raise ProjectError("project_sync_active")

    def account(self) -> dict[str, Any]:
        account = self.data.config(ACCOUNT)
        if not account or not account.get("credential_ref"):
            raise ProjectError("project_inbox_required")
        return account

    def specs(self, account: dict[str, Any]) -> dict[str, ProjectSpec]:
        values = self.data.config("projects:" + account["scope"]) or {}
        return {
            code: ProjectSpec.model_validate(value) for code, value in values.items()
        }

    async def connect(
        self, email: str, password: str, server: str, auto_sync: bool
    ) -> None:
        self.require_idle()
        if self.data.config(ACCOUNT):
            raise ProjectError("project_disconnect_first")
        try:
            host, port = imap_endpoint(email, server, 993)
        except ValueError as exc:
            raise ProjectError("project_imap_host_required", 422) from exc
        account = dict(
            email_address=email,
            imap_host=host,
            imap_port=port,
            auto_sync=auto_sync,
            scope=cache_key("project", host, port, email.casefold()),
        )
        self.connecting = True
        try:
            reader = self.workspace.reader(account)
            folders = await asyncio.to_thread(
                reader.list_folders, {"username": email, "password": password}
            )
            if not any(
                f.folder_ref.casefold() in {"inbox", '"inbox"'} and f.selectable
                for f in folders
            ):
                raise ProjectError("project_inbox_required")
            account["credential_ref"] = (
                self.workspace.credentials.store_imap_credential(
                    tenant_id=TENANT,
                    subject_id=AGENT,
                    username=email,
                    password=password,
                )
            )
            self.data.set_config(ACCOUNT, account)
        except ProjectError:
            raise
        except Exception as exc:
            raise ProjectError("project_connection_failed", 503) from exc
        finally:
            self.connecting = False

    def disconnect(self) -> None:
        self.require_idle()
        account = self.account()
        self.workspace.credentials.revoke_imap_credential(
            tenant_id=TENANT, subject_id=AGENT, credential_ref=account["credential_ref"]
        )
        self.data.set_config(ACCOUNT, {})

    def configure(self, spec: ProjectSpec) -> None:
        self.require_idle()
        account = self.account()
        specs = self.specs(account)
        if spec.code in specs and "agent" not in spec.model_fields_set:
            # Earlier clients only edit mailbox routing and access lists.
            spec = spec.model_copy(update={"agent": specs[spec.code].agent})
        if evaluate_text(spec.agent.responsibility).categories:
            raise ProjectError("project_sensitive_responsibility", 422)
        if spec.alias and any(
            spec.alias.casefold() == other.alias.casefold() and other.code != spec.code
            for other in specs.values()
        ):
            raise ProjectError("project_alias_conflict")
        if spec.alias.casefold() == account["email_address"].casefold():
            raise ProjectError("project_alias_conflict")
        specs[spec.code] = spec
        self.data.set_config(
            "projects:" + account["scope"],
            {k: v.model_dump() for k, v in specs.items()},
        )

    def automation(self, enabled: bool) -> None:
        self.require_idle()
        self.data.set_config(ACCOUNT, {**self.account(), "auto_sync": enabled})

    def coverage(self, scope: str) -> dict[str, Any]:
        return {
            **(self.data.config("coverage:" + scope) or {}),
            "running": self.active(),
            "counts": self.store.counts(scope),
        }

    def _build_report(
        self, scope: str, project: ProjectSpec, period: Period, now: datetime
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        events = self.store.events(scope, project.code)
        report = build_report(project.name, events, period, now)
        status = self.coverage(scope)
        counts = status["counts"]
        incomplete = bool(
            not status.get("last_sync")
            or status.get("error")
            or status.get("has_more")
            or status["running"]
            or status.get("total") != status.get("visible")
            or any(
                counts.get(key)
                for key in ("retry", "partial", "unassigned", "ambiguous")
            )
        )
        report["coverage"] = {
            "last_sync": status.get("last_sync"),
            "incomplete": incomplete,
        }
        if incomplete:
            report["text"] += "\n收件或分析覆盖尚不完整，结论仅基于已确认的内容。"
        return report, events

    def report(
        self, code: str, period: Period, subject: str | None = None
    ) -> dict[str, Any]:
        account = self.account()
        project = self.specs(account).get(code)
        if not project or (subject is not None and not project.allows(subject)):
            raise ProjectError("project_not_found", 404)
        can_review = subject is None or project.allows(subject, review=True)
        report, events = self._build_report(
            account["scope"], project, period, datetime.now(UTC)
        )
        if can_review:
            for event in report["pending"]:
                current = next(
                    (
                        it
                        for it in report["items"]
                        if it["topic"].casefold() == event["topic"].casefold()
                    ),
                    None,
                )
                event["expected_revision"] = current["revision"] if current else None
                event["stale"] = bool(
                    current and current["sequence"] > event["sequence"]
                )
            report["history"] = [e for e in events if e["status"] != "pending"]
        else:
            report["pending"] = []
            report["changes"] = [
                {key: e[key] for key in ("topic", "summary", "kind", "due", "owner")}
                for e in report["changes"]
            ]
            report["items"] = [
                {
                    key: value
                    for key, value in it.items()
                    if key
                    not in {
                        "sequence",
                        "source",
                        "revision",
                        "plan_source",
                        "risk_source",
                    }
                }
                for it in report["items"]
            ]
        return report

    def review(
        self,
        code: str,
        event_id: str,
        approve: bool,
        expected: str | None,
        subject: str | None = None,
    ) -> None:
        account = self.account()
        project = self.specs(account).get(code)
        if not project or (
            subject is not None and not project.allows(subject, review=True)
        ):
            raise ProjectError("project_not_found", 404)
        self.store.review(
            account["scope"], code, subject or SUBJECT, event_id, approve, expected
        )

    def dashboard(self, code: str | None, period: Period) -> dict[str, Any]:
        account = self.data.config(ACCOUNT)
        if not account:
            return {
                "account": None,
                "projects": [],
                "report": None,
                "coverage": {},
                "unassigned": [],
            }
        specs = self.specs(account)
        code = code if code in specs else next(iter(specs), None)
        scope = account["scope"]
        return {
            "account": {
                **{k: account[k] for k in ("email_address", "imap_host", "auto_sync")},
                "scope": scope,
                "connected": True,
            },
            "projects": [s.model_dump() for s in specs.values()],
            "selected": code,
            "coverage": self.coverage(scope),
            "report": self.report(code, period) if code else None,
            "scheduled_report": self.data.config(f"project-report:{scope}:{code}")
            if code
            else None,
            "unassigned": self.store.queue(scope, "unassigned"),
            "partial": [
                r for r in self.store.queue(scope, "partial") if r["project"] == code
            ],
        }

    def _scheduled_reports(self, account: dict[str, Any], now: datetime) -> None:
        scope = account["scope"]
        for spec in self.specs(account).values():
            cadence = spec.agent.cadence
            if cadence == "manual":
                continue
            key = f"project-report:{scope}:{spec.code}"
            try:
                if spec.agent.report_due(now, self.data.config(key)):
                    report, _ = self._build_report(scope, spec, cadence, now)
                    # Keep only the latest confirmed text in the encrypted local store.
                    self.data.set_config(
                        key,
                        {
                            "date": report["date"],
                            "period": cadence,
                            "text": report["text"],
                            "generated_at": now.astimezone(BUSINESS_TZ).isoformat(),
                        },
                    )
            except Exception:
                # A failed local snapshot must not stop mail collection or other projects.
                logger.exception("Could not generate scheduled project report")

    async def _schedule(self) -> None:
        loop = asyncio.get_running_loop()
        next_sync = loop.time()
        while True:
            try:
                account = self.data.config(ACCOUNT)
                if account:
                    self._scheduled_reports(account, datetime.now(UTC))
                if loop.time() >= next_sync:
                    next_sync = loop.time() + 300
                    if (
                        account
                        and account.get("auto_sync")
                        and self.workspace.model_settings("projects").ai_gateway_enabled
                        and self.specs(account)
                        and not self.active()
                    ):
                        self.start()
            except Exception as exc:
                logger.warning("Project schedule check failed (%s)", type(exc).__name__)
            # Wake on minute boundaries, including 23:59, without polling IMAP faster.
            delay = 60 - datetime.now(UTC).second
            until_sync = next_sync - loop.time()
            await asyncio.sleep(min(delay, until_sync) if until_sync > 0 else delay)

    def start(
        self, *, reset: bool = False, claim: tuple[int, str] | None = None
    ) -> None:
        self.require_idle()
        account = self.account()
        specs = self.specs(account)
        if not specs or (claim and claim[1] not in specs):
            raise ProjectError("project_required")
        if claim and not self.store.can_claim(account["scope"], claim[0]):
            raise ProjectError("project_not_found", 404)
        self.task = asyncio.create_task(self._run(account, specs, reset, claim))

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.automation(False)

    async def _run(
        self,
        account: dict[str, Any],
        specs: dict[str, ProjectSpec],
        reset: bool,
        claim: tuple[int, str] | None,
    ) -> None:
        scope = account["scope"]
        key = "coverage:" + scope
        status = self.data.config(key) or {}
        if reset:
            status = {"has_more": True}
        try:
            if claim:
                raw, validity, uid = self.store.source(scope, claim[0], "")
                await self._process(account, specs, validity, uid, raw, claim[1])
                return
            credential = self.workspace.credentials.resolve_imap_credential(
                tenant_id=TENANT,
                subject_id=AGENT,
                credential_ref=account["credential_ref"],
            )
            if not credential or credential["username"] != account["email_address"]:
                raise ProjectError("project_connection_failed")
            reader = self.workspace.reader(account)
            retries = self.store.queue(scope, "retry")
            registered = self.store.registered(scope, status.get("validity", ""))
            status.update(error=None, has_more=True)
            self.data.set_config(key, status)
            while True:
                page = await asyncio.to_thread(
                    reader.read_page,
                    credential,
                    uid_validity=status.get("validity"),
                    after_uid=status.get("cursor", 0),
                    registered_uids=registered,
                    limit=10,
                )
                if not status.get("validity"):
                    # A reset rediscovers the UID epoch. Reuse its durable rows,
                    # including retries, which are processed separately below.
                    registered = self.store.registered(scope, page.uid_validity)
                    status["cursor"] = max(registered, default=0)
                status.update(
                    validity=page.uid_validity,
                    total=page.known_total_count,
                    visible=page.uid_search_count,
                )
                self.data.set_config(key, status)
                for msg in page.messages:
                    if msg.uid in registered:
                        continue
                    await self._process(
                        account, specs, page.uid_validity, msg.uid, msg.raw_message
                    )
                    registered.add(msg.uid)
                    status["cursor"] = max(status.get("cursor", 0), msg.uid)
                    self.data.set_config(key, status)
                    await asyncio.sleep(0)
                if not page.has_more:
                    break
                if not page.messages:
                    raise ProjectError("project_sync_failed")
            for row in retries:
                validity, uid = row["validity"], row["uid"]
                if row.get("cached"):
                    raw, _, _ = self.store.source(scope, int(row["id"]), row["project"])
                else:
                    try:
                        raw = await asyncio.to_thread(
                            reader.fetch_by_uid, credential, "INBOX", validity, uid
                        )
                    except ImapInventoryError:
                        continue
                await self._process(
                    account, specs, validity, uid, raw, row.get("claimed")
                )
            status.update(last_sync=datetime.now(UTC).isoformat(), has_more=False)
        except asyncio.CancelledError:
            status["error"] = "project_stopped"
            raise
        except (ProjectError, ImapInventoryError) as exc:
            status["error"] = exc.code
        except Exception:
            status["error"] = "project_sync_failed"
        finally:
            self.data.set_config(key, status)

    async def _process(
        self,
        account: dict[str, Any],
        specs: dict[str, ProjectSpec],
        validity: str,
        uid: int,
        raw: bytes | None,
        claim: str | None = None,
    ) -> None:
        scope = account["scope"]
        code = ""
        mid = ""
        try:
            if not raw or len(raw) > MAX_MESSAGE_BYTES:
                raise ValueError("unreadable")
            parsed, addresses, refs, automatic = await asyncio.to_thread(
                parse_project_mail, raw, self.workspace, "project:" + scope
            )
            subject = parsed["subject"]
            sender = parsed["sender"]
            mid = parsed["message_id"]
            content = "\n".join(
                [
                    subject,
                    sender,
                    parsed["body_text"],
                    *(f"{a['name']}\n{a['text']}" for a in parsed["attachments"]),
                ]
            )
            if (
                automatic
                or SENSITIVE.search(content)
                or any(
                    category != "phone_number"
                    for category in evaluate_text(content).categories
                )
            ):
                self.store.save(scope, validity, uid, "excluded", {})
                return
            linked = self.store.references(scope, refs)
            matches = match_projects(specs.values(), content, addresses, linked)
            if claim:
                matches.add(claim)
            if len(matches) > 1:
                self.store.save(scope, validity, uid, "ambiguous", {})
                return
            metadata = {
                "subject": subject[:300],
                "sender": sender[:200],
                "date": parsed["date"][:100],
            }
            fingerprint = cache_key(mid or parsed["date"], content)
            prior = self.store.existing(scope, fingerprint)
            if prior is not None:
                # A replay may refer to this very row. The store keeps finalized rows intact.
                self.store.save(scope, validity, uid, "duplicate", {})
                return
            if not matches:
                self.store.save(scope, validity, uid, "unassigned", metadata, raw=raw)
                return
            code = next(iter(matches))
            project = specs[code]
            parts, partial = evidence_parts(parsed)
            agent = project.agent
            if not agent.include_attachments:
                parts = parts[:2]
            context = [
                {
                    "topic": e["topic"],
                    "kind": e["kind"],
                    "summary": e["summary"][:100],
                    "status": e["status"],
                    "due": e["due"],
                }
                for e in self.store.recent(scope, code)
                if e["kind"] in agent.kinds
                and (agent.include_attachments or e["source_part"] < 2)
            ]
            if not any(parts[1:]):
                changes = []
                partial = True
            else:
                answer = await call_structured_model(
                    self.workspace.model_settings("projects"),
                    system_prompt=AGENT_PROMPT,
                    payload={
                        "project": project.name,
                        "responsibility": agent.responsibility,
                        "allowed_kinds": agent.kinds,
                        "sent": metadata["date"],
                        "recent": context,
                        "subject_body_attachments": parts,
                    },
                    max_tokens=2400,
                )
                sent = None
                try:
                    stamp = parsedate_to_datetime(metadata["date"])
                    if stamp.tzinfo:
                        sent = stamp.astimezone(BUSINESS_TZ).date()
                except (ValueError, TypeError, OverflowError):
                    pass
                issues: list[str] = []
                changes = validate_changes(
                    answer, parts, allowed_kinds=agent.kinds, sent=sent, issues=issues
                )
                partial |= bool(issues)
            for change in changes:
                change["owner"] = change["owner"] or project.owner
            self.store.save(
                scope,
                validity,
                uid,
                "partial" if partial else "processed",
                metadata,
                raw=raw,
                project=code,
                changes=changes,
                fingerprint=fingerprint,
                internet_id=cache_key(mid) if mid else None,
            )
        except (
            GatewayError,
            ValueError,
            KeyError,
            TypeError,
            MessageError,
            IndexError,
        ) as exc:
            self.store.save(
                scope,
                validity,
                uid,
                "retry",
                {
                    "error": getattr(exc, "code", "project_analysis_invalid"),
                    "claimed": claim,
                    "cached": bool(code),
                },
                raw=raw if code else None,
                project=code,
                internet_id=cache_key(mid) if code and mid else None,
            )
