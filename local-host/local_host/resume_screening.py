"""Durable, read-only mailbox screening orchestration for the local product."""

from __future__ import annotations

import asyncio
import hashlib
import json
import smtplib
import ssl
from contextlib import suppress
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from mailhub.connectors.endpoints import imap_endpoint, smtp_endpoint
from mailhub.connectors.imap_inventory import (
    ImapMailboxReader,
    ImapInventoryError,
    _logout,
    _search_uids,
    _select_readonly,
    _status_counts,
)
from local_host.attachment_parser import (
    parse_mail,
    needs_parse,
    engine as parser_engine,
)
from mailhub.resumes.screening import (
    HEADER_PROMPT,
    RESUME_PROMPT,
    Criteria,
    group_assessment,
    model_text,
    validate_assessment,
)

from local_host.ai import call_structured_model, gateway_health
from local_host.config import HostSettings
from local_host.screening_store import ScreeningStore, mailbox_scope, cache_identity
from local_host.stores import LocalStores

TENANT = "b4-tenant"
SUBJECT = "b4-user"
PROMPT_VERSION = "resume-evidence-v1"


class ScreeningError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def open_smtp(account: dict[str, Any], settings: HostSettings) -> smtplib.SMTP:
    """Use the same verified transport for login checks and explicit sends."""
    try:
        host, port = smtp_endpoint(
            account["email_address"],
            account.get("smtp_host", settings.smtp_host),
            account.get("smtp_port", settings.smtp_port),
        )
    except ValueError as exc:
        raise ScreeningError(str(exc)) from None
    context = ssl.create_default_context()
    implicit = port != 587 if account.get("custom_servers") else port == 465
    client = (
        smtplib.SMTP_SSL(host, port, timeout=30, context=context)
        if implicit
        else smtplib.SMTP(host, port, timeout=30)
    )
    try:
        client.ehlo()
        if not implicit:
            if not client.has_extn("starttls"):
                raise ScreeningError("smtp_tls_unavailable")
            client.starttls(context=context)
            client.ehlo()
        return client
    except Exception:
        client.close()
        raise


def cache_key(*parts: Any) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


class ScreeningService:
    def __init__(self, settings: HostSettings, stores: LocalStores) -> None:
        self.settings = settings
        self.credentials = stores
        self.store = ScreeningStore(settings.database_path, settings.encryption_secret)
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.cancelled: set[str] = set()
        self.start_lock = asyncio.Lock()
        self.mailbox: Any = None
        self.gateway: dict[str, Any] = {
            "status": "unknown",
            "model": settings.ai_gateway_model,
            "code": None,
        }

    def initialize(self) -> None:
        self.store.initialize()
        self.store.recover()

    async def close(self) -> None:
        if self.mailbox:
            await self.mailbox.close()
        for task in self.tasks.values():
            task.cancel()
        if self.tasks:
            await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)

    def active_id(self) -> str | None:
        return next((key for key, task in self.tasks.items() if not task.done()), None)

    def model_settings(self, purpose: str = "") -> HostSettings:
        if self.settings.model_delegate is not None:
            return self.settings
        saved = self.store.config("gateway")
        if purpose:
            bindings = self.store.config("gateway_assignments") or {}
            profile_id = bindings.get(purpose)
            # Legacy and environment-backed profiles have the stable ID "original".
            if profile_id and profile_id != (saved or {}).get("id", "original"):
                others = self.store.config("gateway_alternatives") or {}
                saved = others.get(profile_id)
                if not saved or saved.get("id") != profile_id:
                    raise ScreeningError("model_gateway_profile_missing")
        if not saved:
            return self.settings
        return replace(
            self.settings,
            ai_gateway_url=saved["base_url"],
            ai_gateway_model=saved["model"],
            ai_gateway_api_key=saved["api_key"],
        )

    def status(self) -> dict[str, Any]:
        account = self.store.config("account") or {}
        config = self.model_settings()
        gateway = {
            **self.gateway,
            "model": config.ai_gateway_model,
            "base_url": config.ai_gateway_url or "",
        }
        if not config.ai_gateway_enabled:
            gateway.update(status="unconfigured", code="model_gateway_unconfigured")
        return {
            "account": {
                "email_address": account.get("email_address", ""),
                "connected": bool(account),
                **{
                    k: account[k]
                    for k in (
                        "custom_servers",
                        "imap_host",
                        "imap_port",
                        "smtp_host",
                        "smtp_port",
                    )
                    if k in account
                },
            },
            "folders": account.get("folders", []),
            "gateway": gateway,
            "attachment_parser": parser_engine(),
            "active_job_id": self.active_id(),
        }

    async def check_gateway(
        self, settings: HostSettings | None = None
    ) -> dict[str, Any]:
        settings = settings or self.model_settings()
        health = await gateway_health(settings)
        if settings == self.model_settings():
            self.gateway = health
        return health

    def reader(self, account: dict[str, Any]) -> ImapMailboxReader:
        return ImapMailboxReader(
            imap_host=account["imap_host"], imap_port=account["imap_port"]
        )

    def credential(self, account: dict[str, Any]) -> dict[str, str]:
        credential = self.credentials.resolve_imap_credential(
            credential_ref=account["credential_ref"],
            tenant_id=TENANT,
            subject_id=SUBJECT,
        )
        if credential is None or (
            credential.get("username", "").casefold()
            != account["email_address"].casefold()
        ):
            raise ScreeningError("mailbox_credential_unavailable")
        return credential

    def mail_servers(
        self,
        email: str,
        imap_host: str = "",
        imap_port: int = 993,
        smtp_host: str = "",
        smtp_port: int = 465,
    ) -> dict[str, Any]:
        custom = bool(imap_host or smtp_host)
        if custom and not (imap_host and smtp_host):
            raise ScreeningError("mailbox_servers_incomplete")
        try:
            host, port = imap_endpoint(
                email,
                imap_host if custom else self.settings.imap_host,
                imap_port if custom else self.settings.imap_port,
            )
            try:
                outgoing, submission = smtp_endpoint(
                    email,
                    smtp_host if custom else self.settings.smtp_host,
                    smtp_port if custom else self.settings.smtp_port,
                )
            except ValueError:
                if custom:
                    raise
                # Legacy IMAP-only accounts remain usable for reading.
                outgoing, submission = "", 465
        except ValueError as exc:
            raise ScreeningError(str(exc)) from None
        if custom and (
            host != imap_host.casefold().rstrip(".")
            or outgoing != smtp_host.casefold().rstrip(".")
        ):
            raise ScreeningError("mailbox_provider_mismatch")
        return dict(
            email_address=email,
            imap_host=host,
            imap_port=port,
            smtp_host=outgoing,
            smtp_port=submission,
            custom_servers=custom,
        )

    def _probe_inbox(self, account: dict[str, Any], password: str) -> dict[str, Any]:
        try:
            client = self.reader(account)._connect(
                {"username": account["email_address"], "password": password}
            )
            try:
                total = _status_counts(client, "INBOX").get("MESSAGES", 0)
                _, selected = _select_readonly(client, "INBOX", None)
                status, data = client.uid("SEARCH", "", "ALL")
                if (
                    status != "OK"
                    or not data
                    or not any(isinstance(row, bytes) for row in data)
                ):
                    raise ImapInventoryError("imap_search_failed")
                visible = len(_search_uids(data))
                total = max(
                    total,
                    selected,
                    visible,
                    _status_counts(client, "INBOX").get("MESSAGES", 0),
                )
                return {"ok": True, "reported": total, "visible": visible}
            finally:
                _logout(client)
        except Exception:
            return {"ok": False, "code": "imap_check_failed"}

    def _probe_smtp(self, account: dict[str, Any], password: str) -> dict[str, Any]:
        try:
            client = open_smtp(account, self.settings)
            try:
                client.login(account["email_address"], password)
            finally:
                with suppress(Exception):
                    client.quit()
        except ScreeningError as exc:
            return {"ok": False, "code": exc.code}
        except smtplib.SMTPAuthenticationError:
            return {"ok": False, "code": "smtp_authentication_failed"}
        except Exception:
            return {"ok": False, "code": "smtp_connection_failed"}
        return {"ok": True}

    async def check_mailbox(
        self, email: str, password: str, **servers: Any
    ) -> dict[str, Any]:
        account = self.mail_servers(email, **servers)
        inbox, outgoing = await asyncio.gather(
            asyncio.to_thread(self._probe_inbox, account, password),
            asyncio.to_thread(self._probe_smtp, account, password),
        )
        return {"imap": inbox, "smtp": outgoing}

    async def connect(
        self,
        email: str,
        password: str,
        *,
        before_switch: Callable[[], None] | None = None,
        **servers: Any,
    ) -> dict[str, Any]:
        previous = self.store.config("account")
        async with self.start_lock:
            return await self._connect(
                email, password, previous, before_switch, **servers
            )

    async def _connect(
        self,
        email: str,
        password: str,
        previous: dict[str, Any] | None,
        before_switch: Callable[[], None] | None,
        **servers: Any,
    ) -> dict[str, Any]:
        if self.active_id():
            raise ScreeningError("screening_job_active")
        account = self.mail_servers(email, **servers)
        folders = await asyncio.to_thread(
            self.reader(account).list_folders, {"username": email, "password": password}
        )
        if account["custom_servers"]:
            smtp = await asyncio.to_thread(self._probe_smtp, account, password)
            if not smtp["ok"]:
                raise ScreeningError(smtp["code"])
        if previous != self.store.config("account"):
            raise ScreeningError("screening_account_changed")
        if before_switch:
            before_switch()
        # Bind only after successful IMAP authentication. Seed legacy namespaces
        # from the original opaque ref without ever reusing that login credential.
        key = "mailbox-binding:" + mailbox_scope(account)
        changes: dict[str, dict[str, Any] | None] = {}
        if previous and previous.get("credential_ref"):
            old_key = "mailbox-binding:" + mailbox_scope(previous)
            changes[old_key] = {
                "workspace_ref": previous.get("workspace_ref")
                or previous["credential_ref"],
                "cache_scope": cache_identity(previous),
            }
        binding = (
            changes.get(key)
            or self.store.config(key)
            or {"workspace_ref": uuid4().hex, "cache_scope": mailbox_scope(account)}
        )
        ref = self.credentials.store_imap_credential(
            tenant_id=TENANT, subject_id=SUBJECT, username=email, password=password
        )
        account.update(
            credential_ref=ref,
            workspace_ref=binding["workspace_ref"],
            cache_scope=binding["cache_scope"],
            folders=[
                {
                    "name": f.name,
                    "folder_ref": f.folder_ref,
                    "attributes": list(getattr(f, "attributes", ())),
                }
                for f in folders
                if f.selectable
            ],
        )
        changes.update({key: binding, "account": account})
        self.store.update_configs(changes)
        return self.status()["account"]

    async def start(self, criteria: Criteria, *, assist=None) -> dict[str, Any]:
        async with self.start_lock:
            return await self._start(criteria, assist=assist)

    async def _start(self, criteria: Criteria, *, assist=None) -> dict[str, Any]:
        if self.active_id():
            raise ScreeningError("screening_job_active")
        account = self.store.config("account")
        if not account:
            raise ScreeningError("mailbox_not_connected")
        allowed = {f["folder_ref"] for f in account["folders"]}
        aliases = {f["name"]: f["folder_ref"] for f in account["folders"]}
        criteria = criteria.model_copy(
            update={
                "folders": list(
                    dict.fromkeys(
                        folder if folder in allowed else aliases.get(folder, folder)
                        for folder in criteria.folders
                    )
                )
            }
        )
        if any(folder not in allowed for folder in criteria.folders):
            raise ScreeningError("folder_not_available")
        settings = self.model_settings("screening")
        health = await self.check_gateway(settings)
        if health["status"] != "ready":
            raise ScreeningError(str(health.get("code") or "model_gateway_unavailable"))
        if settings != self.model_settings("screening"):
            raise ScreeningError("model_gateway_profiles_changed")
        job: dict[str, Any] = {
            "id": str(uuid4()),
            "status": "queued",
            "created_at": datetime.now(UTC).isoformat(),
            "criteria": criteria.model_dump(),
            "progress": {
                "stage": "等待扫描",
                "scanned": 0,
                "total": 0,
                "processed": 0,
                "candidates": 0,
            },
            "coverage": [],
            "results": [],
            "error_code": None,
            "model": settings.ai_gateway_model,
            "prompt_version": PROMPT_VERSION,
            "account_email": account["email_address"],
            "account_scope": mailbox_scope(account),
        }
        if account != self.store.config("account"):
            raise ScreeningError("screening_account_changed")
        if assist:
            from local_host._assist_job import submission

            job["id"], job["assist_key"] = submission(assist, criteria)
            if not self.store.insert_job(job):
                prior = self.store.job(job["id"])
                if prior is None or prior.get("assist_key") != job["assist_key"]:
                    raise ScreeningError("screening_request_changed")
                return prior
        else:
            self.store.save_job(job)
        self._launch(job["id"])
        return job

    def _launch(self, job_id: str) -> None:
        self.cancelled.discard(job_id)
        task = asyncio.create_task(self._run(job_id))
        self.tasks[job_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(job_id, None))

    async def retry(self, job_id: str) -> dict[str, Any]:
        if self.active_id():
            raise ScreeningError("screening_job_active")
        job = self.store.job(job_id)
        if not job:
            raise ScreeningError("screening_job_not_found")
        account = self.store.config("account")
        if (
            not account
            or job["account_email"].casefold() != account["email_address"].casefold()
        ):
            raise ScreeningError("screening_account_changed")
        # A new run preserves the original result history even if rescanning fails.
        # Content/model caches reuse successful work with matching inputs.
        resumed = await self.start(Criteria.model_validate(job["criteria"]))
        resumed["retry_of"] = job_id
        self.store.save_job(resumed)
        return resumed

    def cancel(self, job_id: str) -> dict[str, Any]:
        job = self.store.job(job_id)
        if not job:
            raise ScreeningError("screening_job_not_found")
        if job_id in self.tasks:
            self.cancelled.add(job_id)
            job["progress"]["stage"] = "正在取消"
        elif job["status"] in {"queued", "running", "interrupted"}:
            job["status"] = "cancelled"
        self.store.save_job(job)
        return job

    def _check_cancel(self, job: dict[str, Any]) -> None:
        if job["id"] in self.cancelled:
            raise asyncio.CancelledError

    async def _run(self, job_id: str) -> None:
        job = self.store.job(job_id)
        assert job is not None
        try:
            await self._process(job)
        except asyncio.CancelledError:
            job.update(
                status="cancelled" if job_id in self.cancelled else "interrupted"
            )
            job["progress"]["stage"] = (
                "已取消" if job_id in self.cancelled else "服务中断，可继续"
            )
        except Exception as exc:
            # Codes only: network/model error bodies can contain credentials or mail.
            code = getattr(exc, "code", None)
            if (
                not code
                and isinstance(exc, ValueError)
                and str(exc).startswith("model_")
            ):
                code = str(exc)
            job.update(status="failed", error_code=str(code or "screening_failed"))
            job["progress"]["stage"] = "筛选中断，可重试"
        finally:
            self.store.save_job(job)

    async def _process(self, job: dict[str, Any]) -> None:
        account = self.store.config("account")
        if not account:
            raise ScreeningError("mailbox_not_connected")
        credential = self.credential(account)
        reader = self.reader(account)
        settings = self.model_settings("screening")
        criteria = Criteria.model_validate(job["criteria"])
        job.update(status="running", error_code=None, coverage=[])
        job["progress"] = {
            "stage": "扫描邮件",
            "scanned": 0,
            "total": 0,
            "processed": 0,
            "candidates": 0,
        }
        self.store.save_job(job)
        work: list[dict[str, Any]] = []
        for folder in criteria.folders:
            self._check_cancel(job)
            snapshot = await asyncio.to_thread(reader.read_headers, credential, folder)
            memory_key = "coverage:" + cache_key(cache_identity(account), folder)
            previous = self.store.config(memory_key) or {}
            reported = max(
                snapshot.known_total_count or 0, previous.get("reported_total", 0)
            )
            gaps = list(snapshot.gaps)
            if reported > snapshot.headers_fetched_count:
                gaps.append(
                    "服务器历史计数高于当前可读数量，请检查客户端收取范围是否为全部邮件。"
                )
            coverage = {
                "folder": folder,
                "reported_total": reported,
                "visible_count": snapshot.uid_search_count,
                "read_count": snapshot.headers_fetched_count,
                "complete": snapshot.complete
                and reported <= snapshot.headers_fetched_count,
                "coverage_scope": "provider_visible",
                "gaps": list(dict.fromkeys(gaps)),
                "uid_validity": snapshot.uid_validity,
            }
            self.store.set_config(
                memory_key,
                {
                    "reported_total": reported,
                    "observed_at": datetime.now(UTC).isoformat(),
                },
            )
            job["coverage"].append(coverage)
            for header in snapshot.headers:
                work.append(
                    {
                        "id": cache_key(folder, snapshot.uid_validity, header.uid)[:24],
                        "folder": folder,
                        "validity": snapshot.uid_validity,
                        "uid": header.uid,
                        "size": header.size_bytes,
                        "subject": header.subject,
                        "date": header.date_header or "",
                    }
                )
            job["progress"].update(scanned=len(work), total=len(work))
            self.store.save_job(job)
        # Completed jobs are re-scannable; prior valid model results are reused by source digest.
        job["results"] = []
        job["progress"]["stage"] = "识别应聘邮件"
        candidates: list[dict[str, Any]] = []
        for start in range(0, len(work), 30):
            self._check_cancel(job)
            batch = work[start : start + 30]
            payload = [
                {
                    "id": h["id"],
                    "subject": model_text(h["subject"], limit=500)[0],
                    "subject_truncated": len(h["subject"]) > 500,
                }
                for h in batch
            ]
            key = cache_key(
                "headers",
                cache_identity(account),
                PROMPT_VERSION,
                settings.ai_gateway_url,
                settings.ai_gateway_model,
                payload,
            )
            output = self.store.cached(key)
            if output is None:
                output = await call_structured_model(
                    settings,
                    system_prompt=HEADER_PROMPT,
                    payload={"messages": payload},
                    max_tokens=3500,
                )
            items = output.get("items")
            expected = {h["id"] for h in batch}
            if (
                not isinstance(items, list)
                or len(items) != len(expected)
                or {x.get("id") for x in items if isinstance(x, dict)} != expected
            ):
                raise ScreeningError("model_header_coverage_invalid")
            mapping = {x["id"]: x.get("category") for x in items}
            if any(
                v not in {"accounting", "other_application", "business", "uncertain"}
                for v in mapping.values()
            ):
                raise ScreeningError("model_header_category_invalid")
            self.store.cache(key, output)
            for header in batch:
                if mapping[header["id"]] in {"accounting", "uncertain"}:
                    candidates.append(header)
                else:
                    job["results"].append(
                        self.other_result(header, mapping[header["id"]])
                    )
            job["progress"]["candidates"] = len(candidates)
            self.store.save_job(job)
        # Reuse an IMAP session for a batch instead of logging in for every resume.
        # Model calls may run concurrently, but provider reads stay sequential.
        fetch_errors: dict[str, str] = {}
        for header in candidates:
            header["message_cache_key"] = cache_key(
                "message",
                cache_identity(account),
                header["folder"],
                header["validity"],
                header["uid"],
            )
        pending_messages = [
            h
            for h in candidates
            if needs_parse(self, self.store.cached(h["message_cache_key"]))
        ]
        fetched = len(candidates) - len(pending_messages)
        for folder in criteria.folders:
            pending = [h for h in pending_messages if h["folder"] == folder]
            for start in range(0, len(pending), 25):
                self._check_cancel(job)
                batch = pending[start : start + 25]
                job["progress"]["stage"] = f"读取简历（{fetched} / {len(candidates)}）"
                self.store.save_job(job)
                bodies = await asyncio.to_thread(
                    reader.fetch_many_by_uid,
                    credential,
                    folder,
                    batch[0]["validity"],
                    [h["uid"] for h in batch],
                )
                self._check_cancel(job)
                by_uid = {body.uid: body for body in bodies}
                for header in batch:
                    body = by_uid.get(header["uid"])
                    if body is None or body.raw_message is None or body.error_code:
                        fetch_errors[header["id"]] = (
                            body.error_code
                            if body and body.error_code
                            else "imap_message_not_returned"
                        )
                    else:
                        extracted: dict[str, Any] = await asyncio.to_thread(
                            parse_mail, self, body.raw_message, cache_identity(account)
                        )
                        self.store.cache(header["message_cache_key"], extracted)
                    fetched += 1
        job["progress"]["stage"] = "分析简历"
        self.store.save_job(job)
        semaphore = asyncio.Semaphore(3)

        async def analyze(header: dict[str, Any]) -> None:
            async with semaphore:
                self._check_cancel(job)
                source = {k: header[k] for k in ("folder", "uid", "date", "subject")}
                result: dict[str, Any] = {
                    "id": header["id"],
                    "source": source,
                    "name": "未注明姓名",
                    "residence": "",
                    "residence_evidence": "",
                    "salary_evidence": "",
                    "cost_evidence": "",
                    "group": "读取或分析待重试",
                    "followup": "",
                    "notes": [],
                    "status": "error",
                }
                try:
                    if header["id"] in fetch_errors:
                        raise ScreeningError(fetch_errors[header["id"]])
                    parsed = self.store.cached(header["message_cache_key"])
                    if parsed is None:
                        raise ScreeningError("imap_message_not_returned")
                    sources = [parsed["body_text"]]
                    issues = list(parsed["issues"])
                    for attachment in parsed["attachments"]:
                        if attachment["text"]:
                            sources.append(
                                "附件："
                                + attachment["name"]
                                + "\n"
                                + attachment["text"]
                            )
                        if attachment["status"] not in {"ok", "extracted"}:
                            issues.append(
                                "附件待确认："
                                + attachment["name"]
                                + " ("
                                + attachment["status"]
                                + ")"
                            )
                    text, truncated = model_text("\n\n".join(sources))
                    if truncated:
                        issues.append("简历较长，部分内容尚未纳入分析。")
                    self._check_cancel(job)
                    assessment_key = cache_key(
                        "assessment",
                        cache_identity(account),
                        PROMPT_VERSION,
                        settings.ai_gateway_url,
                        settings.ai_gateway_model,
                        criteria.model_dump(),
                        model_text(header["subject"], limit=500)[0],
                        text,
                    )
                    output = self.store.cached(assessment_key)
                    for attempt in range(2):
                        self._check_cancel(job)
                        if output is None:
                            output = await call_structured_model(
                                settings,
                                system_prompt=RESUME_PROMPT,
                                payload={
                                    "criteria": criteria.model_dump(
                                        exclude={"folders"}
                                    ),
                                    "subject": model_text(header["subject"], limit=500)[
                                        0
                                    ],
                                    "text": text,
                                },
                                max_tokens=2500,
                            )
                        self._check_cancel(job)
                        try:
                            assessed = validate_assessment(output, text)
                            break
                        except ValueError as exc:
                            # A bounded regeneration can recover malformed fields or
                            # non-verbatim evidence; never repair or accept bad evidence.
                            if attempt:
                                if isinstance(exc, ValidationError):
                                    raise ScreeningError(
                                        "model_assessment_schema_invalid"
                                    ) from None
                                raise
                            output = None
                    assert output is not None
                    self.store.cache(assessment_key, output)
                    group, followup = group_assessment(assessed, criteria)
                    result.update(
                        name=assessed.name,
                        residence=assessed.residence,
                        residence_evidence=assessed.residence_evidence,
                        salary_evidence="；".join(
                            s.role + "：" + s.evidence
                            for s in assessed.salary_expectations
                        ),
                        cost_evidence=assessed.cost_evidence,
                        group=group,
                        followup=followup,
                        notes=assessed.notes + issues,
                        status="needs_review" if issues else "reviewed",
                    )
                    if issues:
                        result["group"] = "读取或分析待重试"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    code = getattr(exc, "code", None)
                    if code in {
                        "model_gateway_auth_failed",
                        "model_gateway_unconfigured",
                        "model_gateway_unreachable",
                        "model_gateway_tls_error",
                        "model_gateway_model_invalid",
                        "model_gateway_endpoint_not_found",
                        "model_gateway_rate_limited",
                    }:
                        raise ScreeningError(code) from None
                    if (
                        not code
                        and isinstance(exc, ValueError)
                        and str(exc).startswith("model_")
                    ):
                        code = str(exc)
                    result.update(
                        error_code=str(code or "message_analysis_failed"),
                        followup="读取或模型分析失败，请重试这次任务。",
                    )
                job["results"].append(result)
                job["progress"].update(
                    stage="分析简历", processed=job["progress"]["processed"] + 1
                )
                self.store.save_job(job)

        children = [asyncio.create_task(analyze(h)) for h in candidates]
        try:
            await asyncio.gather(*children)
        except BaseException:
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            raise
        self._check_cancel(job)
        partial = any(not c["complete"] for c in job["coverage"]) or any(
            r["status"] != "reviewed" for r in job["results"]
        )
        job["status"] = "partial" if partial else "completed"
        job["progress"]["stage"] = "筛选完成，部分内容待确认" if partial else "筛选完成"
        self.store.save_job(job)

    @staticmethod
    def other_result(header: dict[str, Any], category: str) -> dict[str, Any]:
        return {
            "id": header["id"],
            "source": {k: header[k] for k in ("folder", "uid", "date", "subject")},
            "name": "其他岗位应聘" if category == "other_application" else "业务邮件",
            "residence": "",
            "residence_evidence": "",
            "salary_evidence": "",
            "cost_evidence": "",
            "group": "其他邮件",
            "followup": "",
            "notes": ["根据邮件主题识别，未进行会计简历深评。"],
            "status": "reviewed",
        }
