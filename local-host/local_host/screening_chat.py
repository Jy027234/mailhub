"""Bounded conversational control for the local resume-screening workflow."""

from __future__ import annotations

import asyncio
import json
import re
from time import time
from collections import Counter
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from pydantic import ValidationError

from local_host.ai import call_structured_model, native_available, native_enabled
from local_host.conversations import (
    ConversationAction,
    Conversations,
    describe,
    hidden_count,
)
from local_host.mail_chat import (
    WorkspaceMailChat,
    contains_blind_address,
    excludes_draft,
    pending_writing,
    requests_letter,
)
from local_host.mail_outbox import draft_request, draft_request_id
from local_host._assist_recovery import draft_receipt
from local_host.mailbox_view import MailboxIndex
from local_host.selected_mail import MailSelection, review as review_selection
from local_host.organizer import Organizer, wants_organization
from local_host.personal import Change, Personal, ProjectPriority, now, personal_key
from local_host.resume_screening import ScreeningError, ScreeningService, cache_key
from local_host.project_inbox import ACCOUNT, ProjectInbox
from mailhub.projects import AUTH_SECRET, BUSINESS_TZ, Period
from mailhub.resumes.screening import Criteria

_MAX_HISTORY_MESSAGES = 200
_MAX_MESSAGE_CHARS = 2_000
_MAX_ANSWER_CHARS = 12_000
_MODEL_CONTEXT_MESSAGES = 8
_MODEL_PAYLOAD_CHARS = 22_000
_MAX_FOLDER_OPTIONS = 20
_MAX_MODEL_REPLY_CHARS = 1_500
# A bare salutation needs neither mailbox access nor a model round trip.
# Never match a prefix of a request or a turn bound to a tool or draft.
_GREETING = re.compile(
    r"(?:你好[呀啊吗]?|您好[呀啊]?|嗨|哈[喽啰]|在吗|早上好|早安|下午好|晚上好|hi|hello|hey)[\s。！!？?~～.]*",
    re.I,
)
_SECRET_VALUE = re.compile(
    rf"(?:{AUTH_SECRET.pattern})\s*(?:是|为|is\b)?\s*[:：=]?\s*[a-z0-9_-]{{4,}}",
    re.I,
)

_ALLOWED_CRITERIA = frozenset(Criteria.model_fields)
_PROTECTED_KEYS = {
    "age",
    "gender",
    "sex",
    "ethnicity",
    "marital_status",
    "pregnancy",
    "health",
    "disability",
    "年龄",
    "性别",
    "民族",
    "婚姻",
    "婚育",
    "健康",
    "残疾",
}
_PROTECTED_TERMS = re.compile(
    r"年龄|年纪|岁数|性别|男性|女性|男士|女士|民族|婚姻|婚育|怀孕|孕育|健康|残疾|疾病|宗教",
    re.IGNORECASE,
)
_SUCCESS_CLAIMS = re.compile(
    r"已(?:经)?(?:开始|启动|创建|完成)|正在(?:筛选|处理)|任务(?:编号|ID)",
    re.IGNORECASE,
)
_PROGRESS_REQUEST = re.compile(
    r"进度|进展|状态|完成了吗|处理到哪里|筛选到哪|多少封|多少份", re.IGNORECASE
)

_SYSTEM_PROMPT = """你是本机简历筛选工作台的条件提取助手，不是通用代理。
只输出JSON对象，字段严格为 action、criteria、reply。action只能是start、clarify、explain。
输出格式示例：{"action":"clarify","criteria":{},"reply":"请补充月薪范围。"}
clarify或explain时criteria必须是空对象{}，不能写null。
criteria只能包含 residence、salary_min、salary_max、skill、folders；禁止输出age、gender、sex、ethnicity、婚育、健康等字段。
只依据用户对话和提供的上次条件提取岗位相关条件。不得按年龄、性别、民族、婚育、健康等受保护属性筛选。
使用最近对话更新上次条件；用户说继续筛选时沿用上次条件，用户改某项时只更新相应条件。
folders只能使用available_folders中的folder_ref；可把用户说的文件夹名称映射到对应folder_ref。首次默认使用INBOX对应的folder_ref。
只有用户明确要求开始/继续筛选且条件足够时action=start；条件不够时action=clarify；询问能力或进度时action=explain。
已有任务正在运行时不得要求新建另一个任务。不要声称任务已启动、已完成或编造进度，实际进度以current_job为准。
不执行发信、移动、删除、标记或其他邮箱操作。reply用简洁中文；需要补充条件时明确询问。"""


class ChatMessage(TypedDict):
    id: str
    role: Literal["user", "assistant"]
    content: str
    created_at: str
    job_id: NotRequired[str]
    outbox_id: NotRequired[str]
    organize_id: NotRequired[str]
    project_query: NotRequired[bool]
    run_id: NotRequired[str]
    read_resume: NotRequired[dict[str, Any]]
    action_receipts: NotRequired[list[dict[str, Any]]]
    goal_report: NotRequired[dict[str, Any]]
    continuation: NotRequired[dict[str, Any]]
    greeting: NotRequired[bool]
    tracking_scope: NotRequired[str]
    mail_scope: NotRequired[str]
    mail_sources: NotRequired[list[dict[str, Any]]]
    steps: NotRequired[list[dict[str, Any]]]
    resolution: NotRequired[str]


class ScreeningChatError(RuntimeError):
    """A safe chat input or state error with a machine-readable code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ScreeningChat:
    def __init__(
        self,
        service: ScreeningService,
        mail: WorkspaceMailChat | None = None,
        projects: ProjectInbox | None = None,
        organizer: Organizer | None = None,
        personal: Personal | None = None,
        mailbox: MailboxIndex | None = None,
    ) -> None:
        self.service = service
        self.mail = mail
        self.mailbox = mailbox or MailboxIndex(service)
        self.projects = projects
        self.organizer = organizer
        self.personal = personal
        self._lock = asyncio.Lock()
        self.progress: dict[str, Any] = {}
        self.review_task: asyncio.Task[Any] | None = None
        self.conversations = Conversations(service.store)

    def require_idle(self) -> None:
        if self._lock.locked():
            raise ScreeningChatError("chat_busy")

    def manage(self, body: ConversationAction) -> dict[str, Any]:
        self.require_idle()
        self.conversations.change(body, self.snapshot()["view"])
        return self.snapshot()

    def history(self) -> list[ChatMessage]:
        return self._visible_messages(self._load_state())

    @staticmethod
    def _visible_messages(state) -> list[ChatMessage]:
        messages = [m.copy() for m in state["messages"][hidden_count(state) :]]
        log = state.get("native_log", {})
        resume = log.get("read_resume")
        if (
            resume
            and len(messages) >= 2
            and messages[-1].get("run_id") == log.get("request")
            and messages[-1]["id"] == resume["reply_id"]
            and resume["expires_at"] > time()
            and native_enabled(state)
        ):
            messages[-1]["read_resume"] = {
                k: resume[k] for k in ("revision", "expires_at")
            }
        return messages

    async def resume_read(
        self, *, control, conversation_id, run_id, request_id, revision
    ):
        if (
            control != "resume"
            # Loading a conversation can create it. A stale resume must be read-only.
            or not native_enabled(self.service.store.config(self.conversations.key()))
            or not self.personal
            or not self.service.model_settings("chat").ai_gateway_enabled
        ):
            raise ScreeningChatError("chat_thread_changed")
        from local_host.native_frontdesk import resume_project

        self.require_idle()
        async with self._lock:
            try:
                return await resume_project(
                    self, conversation_id, run_id, request_id, revision
                )
            except (PermissionError, ValueError, ScreeningError):
                raise ScreeningChatError("chat_thread_changed") from None

    def recall_after(self) -> str:
        # The privacy boundary also applies when the host runs without Agentctl.
        account = self.service.store.config("account")
        if not account or not account.get("credential_ref"):
            return ""
        saved = self.service.store.config(personal_key(account)) or {}
        return str(saved.get("recall_after") or "")

    @staticmethod
    def model_history(messages: list[ChatMessage], after: str) -> list[ChatMessage]:
        """Keep UI history intact. Never reuse pre-reset turns in any model route."""
        result = []
        for item in messages:
            if item.get("greeting"):
                continue
            if after:
                try:
                    if datetime.fromisoformat(
                        item["created_at"]
                    ) <= datetime.fromisoformat(after):
                        continue
                except (ValueError, TypeError, KeyError):
                    # Unverifiable legacy timestamps cannot establish consent.
                    continue
            if not contains_blind_address(item["content"]) and not _SECRET_VALUE.search(
                item["content"]
            ):
                result.append(item)
        return result

    def snapshot(self) -> dict[str, Any]:
        state = self._load_state()
        outbox_id = state.get("last_outbox_id")
        view = state.get("last_view")
        if self.mail:
            records = self.mail.outbox.list()
            ids = {record["id"] for record in records}
            if outbox_id not in ids:
                outbox_id = (
                    records[0]["id"] if records and not state.get("isolated") else None
                )
            if (
                self.projects
                and not view
                and not records
                and not self.service.store.jobs()
            ):
                view = "projects"
            if view not in {
                "outbox",
                "screening",
                "projects",
                "organize",
                "assistant",
                "mailbox",
            }:
                view = "outbox" if records else "screening"
        return {
            "messages": self._visible_messages(state),
            "conversation": {
                **describe(state),
                **(
                    {"trial_available": True}
                    if self.personal
                    and native_available()
                    and self.service.model_settings("chat").ai_gateway_enabled
                    else {}
                ),
                "view": view or "screening",
                "isolated": state.get("isolated", False),
            },
            "job_id": next(
                (m["job_id"] for m in reversed(state["messages"]) if m.get("job_id")),
                None,
            ),
            "organize_id": state.get("organize_id"),
            "project_tab": state.get("project_tab"),
            "project_code": state.get("project_code"),
            "period": state.get("period"),
            "view": view or "screening",
            "outbox_id": outbox_id,
        }

    def select_mail(self, record: dict[str, Any]) -> None:
        state = self._load_state()
        state.update(last_view="outbox", last_outbox_id=record["id"])
        self._save_state(state)

    def assist_progress(self, event):
        labels = {
            "searching": "查找可用操作",
            "reading": "查找原件",
            "analyzing": "分析请求与依据",
            "repairing": "复核请求",
            "awaiting_confirmation": "等待确认",
            "cancelled": "已取消",
        }
        stage = labels.get(event["stage"])
        if stage:
            self.progress.update(stage=stage)

    async def _review_selected(
        self, state, selection_request, message, context, goals=None
    ):
        self.progress.update(
            id=selection_request.request_id,
            selection=selection_request.model_dump(exclude={"request_id"}),
        )
        answer, draft_record, links = await review_selection(
            self,
            selection_request,
            message,
            state,
            **({"allowed_goals": goals} if goals else {}),
        )
        steps = self.progress.get("steps", [])
        project_priority = self.progress.get("project_priority", False)
        assist = {}
        if self.personal and self.service.model_settings("chat").ai_gateway_enabled:
            from local_host.frontdesk import current_report

            assist = current_report()
        receipts = self.progress.get("action_receipts", [])
        goals_report = self.progress.get("goal_report")
        state["last_view"] = (
            "projects"
            if project_priority
            else "outbox"
            if draft_record
            else (context or {}).get("view") or "mailbox"
        )
        if draft_record:
            state["last_outbox_id"] = draft_record["id"]
        user = self._new_message("user", message)
        focused_reply = self._new_message(
            "assistant",
            answer,
            outbox_id=draft_record["id"] if draft_record else None,
        )
        focused_reply["content"] = answer[:12000]
        if assist:
            focused_reply["run_id"] = assist["run_id"]
            state["last_assist"] = assist
        if receipts:
            focused_reply["action_receipts"] = receipts
        if goals_report:
            focused_reply["goal_report"] = goals_report
        if links:
            focused_reply["mail_sources"] = links
        if steps:
            focused_reply["steps"] = steps
        for entry in (user, focused_reply):
            if not project_priority:
                entry["mail_scope"] = selection_request.scope
            entry["project_query"] = True
            state["messages"].append(entry)
        self._save_state(state)
        return {
            "messages": self.history(),
            "view": state["last_view"],
            "job": None,
            "frontdesk": "project_priority" if project_priority else "selected_mail",
            "assist": assist,
            "outbox": draft_record,
        }

    async def send(
        self,
        message: str,
        context: dict[str, Any] | None = None,
        *,
        conversation_id: str | None = None,
        selection_request: MailSelection | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(message, str):
            raise ScreeningChatError("chat_message_invalid")
        message = message.strip()
        if not message:
            raise ScreeningChatError("chat_message_empty")
        if len(message) > _MAX_MESSAGE_CHARS:
            raise ScreeningChatError("chat_message_too_long")

        if selection_request:
            run_id = selection_request.request_id or run_id or uuid4().hex
            selection_request = selection_request.model_copy(
                update={"request_id": run_id}
            )
        planning: AbstractAsyncContextManager[Any]
        if self.personal and self.service.model_settings("chat").ai_gateway_enabled:
            from local_host.frontdesk import planning_session

            run_id = run_id or uuid4().hex
            planning = planning_session(run_id, self.assist_progress)
        else:
            planning = nullcontext()
        async with self._lock, planning:
            state = self._load_state()
            if conversation_id and state["thread_id"] != conversation_id:
                raise ScreeningChatError("chat_thread_changed")
            self.progress = {"id": run_id, "key": state["_key"]}
            self.review_task = asyncio.create_task(
                self._run_request(state, message, context, selection_request, run_id)
            )
            try:
                return await self.review_task
            except asyncio.CancelledError:
                if not self.progress.get("cancelled"):
                    raise
                report = self.progress.get("assist", {})
                return {
                    "messages": self.history(),
                    "frontdesk": "cancelled",
                    "job": None,
                    "assist": {**report, "stop_reason": "cancelled"},
                }
            finally:
                self.review_task = None
                self.progress = {}

    async def _run_request(self, state, message, context, selection_request, run_id):
        with draft_request(
            self, state, run_id, message, context, selection_request
        ) as request:
            blind = contains_blind_address(message)
            if blind or _SECRET_VALUE.search(message):
                # Sensitive values must not enter chat storage or model history.
                state["messages"].append(
                    self._new_message(
                        "user", "设置密送（地址已隐藏）" if blind else "已隐藏验证信息"
                    )
                )
                self._append_and_save(
                    state,
                    self._new_message(
                        "assistant",
                        "请在右侧草稿的密送栏填写地址并核对。本次没有修改草稿或发信。"
                        if blind
                        else "消息可能包含验证码或授权码，未提交给模型。请移除这些信息后再试。",
                    ),
                )
                return {
                    "messages": self.history(),
                    "job": None,
                    "view": state.get("last_view") or "outbox",
                }
            if run_id and self.personal and self.service.store.config("account"):
                # Client retries must not override a later edit, even if the
                # process stopped before the reply reached conversation history.
                receipt = "priority-request:" + cache_key(self.personal.key(), run_id)
                digest = cache_key(
                    state["_key"],
                    state["thread_id"],
                    self.recall_after(),
                    message,
                    context or {},
                    selection_request.model_dump(exclude={"request_id"})
                    if selection_request
                    else None,
                )
                recorded = self.service.store.config(receipt)
                if recorded:
                    if recorded["digest"] != digest:
                        raise ScreeningError("mail_selection_changed")
                    return {
                        "messages": self.history(),
                        "job": None,
                        "view": "projects",
                        "frontdesk": "project_priority",
                        "replayed": True,
                        "action_receipts": recorded["receipts"],
                    }
                self.progress["priority_request"] = (receipt, digest)
            if request:
                existing = self.mail.outbox.request_draft()
                if existing:
                    from local_host._assist_recovery import replay_draft

                    return await replay_draft(self, state, message, run_id, *existing)
            job_binding = None
            if (
                run_id
                and self.personal
                and not selection_request
                and self.service.store.config("account")
            ):
                from local_host import _assist_job

                job_binding = _assist_job.identity(self, state, run_id, message)
                known = self.service.store.job(_assist_job.job_id(job_binding))
                if known:
                    prior = state.get("assist_job")
                    checkpoint = _assist_job.observe(
                        job_binding,
                        known,
                        previous=prior
                        if prior and prior.get("run_id") == run_id
                        else None,
                    )
                    state["assist_job"] = checkpoint
                    self._save_state(state)
                    return {
                        "messages": self.history(),
                        "job": known,
                        "assist_job": checkpoint,
                        "view": "screening",
                        "frontdesk": "screening",
                    }
            if selection_request:
                return await self._review_selected(
                    state, selection_request, message, context
                )
            if (
                self.personal
                and not (set(context or {}) - {"view"})
                and _GREETING.fullmatch(message)
            ):
                view = (
                    (context or {}).get("view") or state.get("last_view") or "mailbox"
                )
                state["last_view"] = view
                for entry in (
                    self._new_message("user", message),
                    self._new_message(
                        "assistant", "你好！今天想先看邮件，还是跟进项目？"
                    ),
                ):
                    entry["greeting"] = True
                    entry["project_query"] = True
                    state["messages"].append(entry)
                self._save_state(state)
                return {
                    "messages": state["messages"][hidden_count(state) :],
                    "job": None,
                    "view": view,
                    "frontdesk": "greeting",
                }
            route = None
            workspace = None
            pending = []
            if (context or {}).get("scope") and (
                not self.personal
                or not self.service.model_settings("chat").ai_gateway_enabled
            ):
                raise ScreeningChatError("model_gateway_unconfigured")
            if (
                self.personal
                and self.service.store.config("account")
                and self.service.model_settings("chat").ai_gateway_enabled
            ):
                from local_host.frontdesk import decide, explain

                session = self.personal.state()
                visible = self.model_history(
                    state["messages"][-12:],
                    session.get("recall_after", ""),
                )
                history = [
                    {"role": m["role"], "text": m["content"][:900]} for m in visible
                ]
                from local_host.workspace_assist import source_binding

                continuation = (
                    len(visible) >= 2
                    and visible[-1]["role"] == "assistant"
                    and visible[-2]["role"] == "user"
                    and source_binding(self, visible[-2], visible[-1], session)
                )
                previous_sources = (
                    visible[-1].get("mail_sources", []) if continuation else []
                )

                groups = self.personal.groups()
                priority = ProjectPriority(self.personal, session, groups)
                brief = dict(
                    priority_projects=priority.catalog,
                    today=now().date().isoformat(),
                    view=state.get("last_view"),
                    conversation=history,
                    selected=context or {},
                    profile=self.personal.context(),
                    projects=[
                        dict(
                            draft_ref=f"D{i}",
                            name=g["name"],
                            progress=g["status"][:180],
                            relationship=session.get("relations", {}).get(g["id"])
                            if not session["temporary"]
                            else None,
                            project_tasks_without_personal_assignment=[
                                (
                                    t["text"],
                                    t["due"],
                                    "预估" if t["estimated"] else "明确",
                                )
                                for t in g["tasks"]
                                if not t["done"]
                            ][:2],
                        )
                        for i, g in enumerate(groups[:20], 1)
                    ],
                )
                if continuation:
                    brief["continuation"] = dict(
                        original=visible[-2]["content"],
                        pending=visible[-1]["content"][:900],
                        run_id=visible[-1]["run_id"],
                    )
                if groups and session.get("brief") and not session["temporary"]:
                    from local_host.workday import enrich

                    work = {"groups": groups, "markdown": ""}
                    enrich(self.personal, work)
                    brief["workday"] = dict(
                        summary=work["agenda"]["summary"],
                        risk=work["agenda"]["risk"],
                        priorities=work["priorities"][:6],
                    )
                selected = (context or {}).get("scope")
                if selected:
                    from local_host.workday import selection

                    group, task = selection(self.personal, context)
                    brief["selected_project"] = dict(project=group["name"], task=task)
                if context and context.get("view"):
                    brief["view"] = context["view"]
                if not session["temporary"]:
                    brief["references"] = session["references"][:6]
                if self.organizer and context and context.get("organize_id"):
                    org = self.organizer.report(context["organize_id"])
                    brief["organization"] = dict(
                        request=org["request"],
                        summary=org["summary"],
                        items=[(m["group"], m["summary"]) for m in org["items"][:18]],
                    )
                if not selected and visible and visible[-1].get("mail_scope"):
                    from local_host.selected_mail import _conversation

                    brief["last_selection"] = _conversation(
                        self,
                        visible,
                        visible[-1]["mail_scope"],
                        session.get("recall_after", ""),
                    )
                if not selected and not any(
                    (context or {}).get(k)
                    for k in ("organize_id", "job_id", "outbox_id", "mode")
                ):
                    from local_host.workspace_assist import ReadSession

                    workspace = ReadSession(self, state, session, previous_sources)
                    if (
                        continuation
                        and not previous_sources
                        and not session["temporary"]
                        and not visible[-1].get("action_receipts")
                        and not visible[-1].get("outbox_id")
                        and not excludes_draft(visible[-2]["content"])
                    ):
                        # A signed open question can supply prior user context
                        # only after a fresh semantic continuation decision.
                        workspace.clarified_request = visible[-2]
                    pending = pending_writing(
                        state["messages"][hidden_count(state) :][-12:]
                    )
                    if pending and all(item in visible for item in pending):
                        brief["pending_draft_request"] = pending[0]["content"][:900]
                    else:
                        pending = []
                    from local_host.writing_task import prepare

                    prepare(workspace, message, pending, session["temporary"])
                    pending = workspace.pending
                    if workspace.prior_task:
                        # Resolve a known unfinished task by ID even if the user
                        # never used conventional compose wording.
                        start = next(
                            (
                                i
                                for i, item in enumerate(visible)
                                if item.get("run_id") == workspace.prior_task["id"]
                                and item["role"] == "assistant"
                            ),
                            None,
                        )
                        if start and visible[start - 1]["role"] == "user":
                            brief["pending_draft_request"] = visible[start - 1][
                                "content"
                            ][:900]
                    elif not pending:
                        brief.pop("pending_draft_request", None)
                    if previous_sources:
                        brief["previous_sources"] = [
                            dict(number=s.get("number"), subject=s.get("subject"))
                            for s in previous_sources
                        ]
                priority.run_id = run_id or priority.run_id
                run: dict[str, Any] = {}
                self.progress["assist"] = run
                route, answer = await decide(
                    self.service.model_settings("chat"),
                    message,
                    brief,
                    workspace=workspace,
                    priority=priority.arguments,
                    run_id=priority.run_id,
                    report=run,
                    progress=self.assist_progress,
                )
                if self.progress.get("cancelled"):
                    raise asyncio.CancelledError
                if run:
                    state["last_assist"] = run
                if route == "memory_result" and workspace:
                    # Native memory execution has already checked the committed version.
                    workspace.check()
                    session = self.personal.state()
                if (
                    state["_key"] != self.conversations.key()
                    or session["version"] != self.personal.state()["version"]
                ):
                    raise ScreeningChatError("chat_thread_changed")

                if workspace and workspace.selection and route == "review_found":
                    workspace.selection.request_id = priority.run_id
                    return await self._review_selected(
                        state, workspace.selection, message, context, workspace.goals
                    )

                def respond(content, view=None, draft=None):
                    state["last_view"] = (
                        view
                        or (context or {}).get("view")
                        or state.get("last_view")
                        or "projects"
                    )
                    for role, text in (("user", message), ("assistant", content)):
                        entry = self._new_message(role, text)
                        entry["project_query"] = True
                        if role == "assistant":
                            entry["run_id"] = priority.run_id
                            resume = getattr(workspace, "read_pause", None)
                            if resume and route == "blocked" and not priority.receipts:
                                state["native_log"]["read_resume"] = dict(
                                    resume, reply_id=entry["id"]
                                )
                            if priority.receipts:
                                entry["action_receipts"] = priority.receipts
                            if draft and draft["id"] == draft_request_id():
                                entry["outbox_id"] = draft["id"]
                                entry["action_receipts"] = [draft_receipt(draft)]
                                state["last_outbox_id"] = draft["id"]
                        if (
                            role == "assistant"
                            and workspace
                            and (
                                route in ("answer", "clarify", "memory")
                                or (
                                    route == "draft_task"
                                    and run.get("engine") == "native"
                                )
                            )
                            and workspace.port.links
                        ):
                            entry["mail_sources"] = workspace.port.links
                        if role == "assistant" and (
                            entry.get("mail_sources") or route == "clarify"
                        ):
                            binding = source_binding(
                                self,
                                state["messages"][-1],
                                entry,
                                self.personal.state(),
                                save=True,
                            )
                            if binding:
                                entry["continuation"] = binding
                        state["messages"].append(entry)
                    self._trim_history(state)
                    self._save_state(state)
                    return {
                        "messages": self.history(),
                        "job": None,
                        "view": state["last_view"],
                        "frontdesk": route,
                        "assist": run,
                    }

                if route == "draft_task":
                    record = workspace.draft_response.get("outbox")
                    result = respond(answer, "outbox" if record else None, record)
                    result["outbox"] = record
                    return result
                if (
                    route == "blocked"
                    and self.projects
                    and re.fullmatch(
                        r"(打开|查看)?(项目)?(日历|日程|待办|项目汇总)", message
                    )
                ):
                    route = "projects"
                if selected and route in (
                    "followup",
                    "mail",
                    "answer",
                ):
                    from local_host.workday import review, selection

                    answer, draft, evidence = await review(
                        self.personal, context, message, history
                    )
                    if self.progress.get("cancelled"):
                        raise asyncio.CancelledError
                    if (
                        state["_key"] != self.conversations.key()
                        or session["version"] != self.personal.state()["version"]
                    ):
                        raise ScreeningChatError("chat_thread_changed")
                    chosen, _ = selection(self.personal, context)
                    self.personal.observe(
                        self.personal.key()[9:25], chosen["id"], "ask"
                    )
                    record = None
                    if (
                        draft
                        and self.mail
                        and route in ("followup", "mail")
                        and not excludes_draft(message)
                        and (
                            requests_letter(message)
                            or re.search(r"回复|回信|催信|跟进信", message)
                        )
                    ):
                        # A progress letter addressed by the user is not a reply
                        # to the author of whatever evidence the model cited.
                        if "@" in message:
                            draft["to"] = self.mail._recipient_addresses(message)
                            draft["review_in_workspace"] = True
                        record = await self.mail.outbox.draft(**draft)
                        state["last_outbox_id"] = record["id"]
                        answer += "\n草稿已保存，请核对收件人和正文。没有发送。"
                    result = respond(answer, "outbox" if record else None, record)
                    result.update(
                        outbox=record, evidence=evidence, frontdesk="followup"
                    )
                    return result
                if route == "project_priority":
                    return respond(
                        priority.apply(
                            self.personal,
                            message,
                            request=self.progress.get("priority_request"),
                        ),
                        "projects",
                    )
                if route == "followup":
                    return respond("请先选择要核对的项目、待办或原件。")
                if route == "memory_result":
                    return respond(answer, "assistant")
                if route == "memory":
                    receipt = await self.personal.remember(message, history)
                    if workspace and workspace.lookup:
                        if (
                            state["_key"] != self.conversations.key()
                            or workspace.account != self.service.store.config("account")
                        ):
                            raise ScreeningChatError("chat_thread_changed")
                        lookup = workspace.lookup
                        workspace = ReadSession(
                            self, state, self.personal.state(), [], read_only=True
                        )
                        lookup_report: dict[str, Any] = {}
                        _, report = await decide(
                            workspace.settings,
                            message,
                            {"today": brief["today"], "question_to_verify": lookup},
                            workspace=workspace,
                            report=lookup_report,
                        )
                        run["independent_lookup"] = lookup_report
                        receipt += "\n\n" + report
                    return respond(receipt, "assistant")
                if route in ("refresh_roles", "learn_style"):
                    learning: Literal["style", "analyze"] = (
                        "style" if route == "learn_style" else "analyze"
                    )
                    updated = await self.personal.change(
                        Change(
                            action=learning,
                            version=session["version"],
                            scope=self.personal.key()[9:25],
                        )
                    )
                    label = "本人已发送" if learning == "style" else "项目邮件"
                    items = [m for m in updated["items"] if m["origin"] == label]
                    active = sum(m["availability"] == "自动生效" for m in items)
                    tentative = sum(m["availability"] == "暂定参考" for m in items)
                    question = next(
                        (
                            m.get("question")
                            for m in items
                            if m["availability"] == "待核实" and m.get("question")
                        ),
                        "",
                    )
                    return respond(
                        f"已分析{label}。{active} 条自动生效，{tentative} 条仅供参考。"
                        + question,
                        "assistant",
                    )
                if route == "references":
                    return respond(
                        "已打开项目参考。请选择项目和资料，点击“搜集参考”调用当前模型。",
                        "assistant",
                    )
                if route in ("assistant", "reminders"):
                    brief["reminders"] = [
                        r
                        for r in self.personal.dashboard()["reminders"]
                        if not r["dismissed"]
                    ][:10]

                    reply = await explain(
                        self.service.model_settings("chat"), message, brief
                    )
                    if (
                        state["_key"] != self.conversations.key()
                        or session["version"] != self.personal.state()["version"]
                    ):
                        raise ScreeningChatError("chat_thread_changed")
                    return respond(reply, "assistant")
                if route in ("answer", "clarify", "blocked"):
                    return respond(answer)
                if route not in ("organize", "mail", "projects", "screening"):
                    return respond("请说明你希望先处理哪一项。")
                if (context or {}).get("mode") == "organize" and route == "mail":
                    return respond(
                        "当前是只读整理。请切换到邮件页后提出写信或发送要求。"
                    )
                if route == "mail" and excludes_draft(message):
                    return respond("本轮未创建草稿，也未发送邮件。")
            if self.organizer and (
                route == "organize"
                or (route is None and wants_organization(message, context))
            ):
                previous = (context or {}).get("organize_id")
                if not previous and state.get("last_view") == "organize":
                    previous = state.get("organize_id")
                sort_id = self.organizer.start(message, previous)
                question = self._new_message("user", message)
                reply = self._new_message(
                    "assistant",
                    "已开始只读整理。可在右侧查看范围、分类和汇总，整理期间可以切换对话。",
                )
                reply["organize_id"] = sort_id
                state.update(last_view="organize", organize_id=sort_id)
                state["messages"].extend([question, reply])
                self._save_state(state)
                return {
                    "messages": self.history(),
                    "job": None,
                    "view": "organize",
                    "organize_id": sort_id,
                }

            user_message = self._new_message("user", message)
            state["messages"].append(user_message)
            self._trim_history(state)
            self._save_state(state)

            if self.projects and (
                route == "projects"
                or (
                    route is None
                    and not re.search(
                        r"撰写|发给|发到|转发|写信|发送|起草|回复|草稿|简历|写.*邮件",
                        message,
                    )
                )
            ):
                project_view = self._project_query(message, context)
                if route == "projects" and project_view is None:
                    project_view = self._project_query("项目 " + message, context)
                if project_view is not None:
                    reply, code, period = project_view
                    state["last_view"] = "projects"
                    user_message["project_query"] = True
                    answer = self._new_message("assistant", reply)
                    answer["project_query"] = True
                    tab = "dedicated"
                    if code is None and not re.search("专用邮箱", message):
                        view = self.projects.tracker.dashboard()
                        account = self.service.store.config(ACCOUNT)
                        if "tracking" in view and (
                            not account
                            or not self.projects.specs(account)
                            or re.search("日历|日程|个人邮箱|自动跟踪", message)
                        ):
                            tab = (
                                "calendar"
                                if re.search("日历|日程", message)
                                else "tasks"
                                if re.search("待办|到期|跟进事项", message)
                                else "summary"
                            )
                            user_message["tracking_scope"] = answer[
                                "tracking_scope"
                            ] = view["tracking"]["scope"]
                    state.update(project_tab=tab, project_code=code, period=period)
                    self._append_and_save(state, answer)
                    return {
                        "messages": self.history(),
                        "job": None,
                        "view": "projects",
                        "project_tab": tab,
                        "project_code": code,
                        "period": period,
                    }

            job, job_summary = self._current_job(state, context)
            # Never feed unscoped project history into recruiting or outgoing mail prompts.
            other_messages = [
                m
                for m in self.model_history(state["messages"], self.recall_after())
                if not m.get("project_query")
            ]
            if self.mail and route in (None, "mail"):
                response = None
                if route == "mail" and workspace:
                    response = await self.mail.compose_report(
                        message, pending, workspace
                    )
                if response is None:
                    response = await self.mail.handle(
                        message,
                        cast(list[dict[str, Any]], other_messages),
                        context=context,
                        last_outbox_id=state.get("last_outbox_id"),
                        current_job=job,
                    )
                if response is None and route == "mail":
                    response = self.mail._response(
                        "请说明要撰写、修改还是查看哪封邮件。本次未创建或发送。", None
                    )
                if response is not None:
                    record = response.get("outbox")
                    outbox_id = (
                        record["id"]
                        if isinstance(record, dict)
                        else response.get("outbox_id")
                    )
                    state["last_view"] = "outbox"
                    # Never reuse a prior draft after a failed/ambiguous request.
                    state["last_outbox_id"] = outbox_id
                    assistant = self._new_message(
                        "assistant", response["reply"], outbox_id=outbox_id
                    )
                    if (
                        record
                        and outbox_id == draft_request_id()
                        and record.get("status") == "draft"
                    ):
                        assistant.update(
                            run_id=run_id, action_receipts=[draft_receipt(record)]
                        )
                    self._append_and_save(state, assistant)
                    return {
                        "messages": self.history(),
                        "job": None,
                        "view": "outbox",
                        "outbox": record,
                    }
            if re.search(r"筛选|简历|居住|薪资|工资|月薪|成本核算", message):
                state["last_view"] = "screening"
            protected_requested = bool(_PROTECTED_TERMS.search(message))
            if job and _PROGRESS_REQUEST.search(message):
                state["last_view"] = "screening"
                reply = self._progress_reply(job)
                if protected_requested:
                    reply = self._protected_notice() + " " + reply
                assistant = self._new_message(
                    "assistant", reply, job_id=str(job.get("id", "")) or None
                )
                self._append_and_save(state, assistant)
                return {"messages": self.history(), "job": job}

            folders = self._available_folders()
            saved_criteria = state.get("last_criteria")
            if (not isinstance(saved_criteria, dict) or not saved_criteria) and job:
                job_criteria = job.get("criteria")
                saved_criteria = (
                    job_criteria if isinstance(job_criteria, dict) else None
                )
            previous_criteria = self._previous_criteria(saved_criteria, folders)
            payload = self._model_payload(
                other_messages,
                folders=folders,
                previous_criteria=previous_criteria,
                current_job=job_summary,
                protected_requested=protected_requested,
            )
            try:
                output = await call_structured_model(
                    self.service.model_settings("chat"),
                    system_prompt=_SYSTEM_PROMPT,
                    payload=payload,
                    max_tokens=900,
                )
            except Exception:
                reply = (
                    "模型服务暂时无法解析筛选条件，本次没有启动筛选。"
                    "请检查模型服务配置后重试。"
                )
                assistant = self._new_message("assistant", reply)
                self._append_and_save(state, assistant)
                return {
                    "messages": self.history(),
                    "job": job
                    if job and job.get("status") in {"queued", "running"}
                    else None,
                }

            action, raw_criteria, model_reply, invalid_extra = self._read_model_output(
                output
            )
            if action is None:
                reply = "我没有理解筛选条件，本次没有启动任务。请说明居住区域、月薪范围和筛选文件夹。"
                assistant = self._new_message("assistant", reply)
                self._append_and_save(state, assistant)
                return {
                    "messages": self.history(),
                    "job": job
                    if job and job.get("status") in {"queued", "running"}
                    else None,
                }

            if invalid_extra:
                if invalid_extra & _PROTECTED_KEYS:
                    reply = self._protected_notice()
                else:
                    reply = (
                        "当前只支持居住区域、月薪范围、岗位技能和邮件文件夹条件。"
                        "本次没有启动筛选。"
                    )
                assistant = self._new_message("assistant", reply)
                self._append_and_save(state, assistant)
                return {
                    "messages": self.history(),
                    "job": job
                    if job and job.get("status") in {"queued", "running"}
                    else None,
                }

            criteria = self._criteria(raw_criteria, previous_criteria, folders)
            if criteria is not None and action == "clarify":
                state["last_criteria"] = criteria.model_dump()

            if action == "start":
                state["last_view"] = "screening"
                if criteria is None:
                    reply = (
                        "筛选条件不完整或无效，本次没有启动任务。"
                        "请确认居住区域、月薪范围和可用文件夹。"
                    )
                    assistant = self._new_message("assistant", reply)
                    self._append_and_save(state, assistant)
                    return {
                        "messages": self.history(),
                        "job": job
                        if job and job.get("status") in {"queued", "running"}
                        else None,
                    }

                # Refresh immediately before the only side effect; the model's
                # earlier context may have become stale while it was responding.
                active_id = self.service.active_id()
                active_job = self.service.store.job(active_id) if active_id else None
                if active_job:
                    reply = self._progress_reply(active_job)
                    if protected_requested:
                        reply = self._protected_notice() + " " + reply
                    assistant = self._new_message(
                        "assistant", reply, job_id=str(active_job.get("id", "")) or None
                    )
                    self._append_and_save(state, assistant)
                    return {"messages": self.history(), "job": active_job}

                try:
                    if job_binding:
                        if job_binding != _assist_job.identity(
                            self, state, run_id, message
                        ):
                            raise ScreeningChatError("chat_thread_changed")
                        started_job = await self.service.start(
                            criteria, assist=job_binding
                        )
                    else:
                        started_job = await self.service.start(criteria)
                except Exception as exc:
                    error_code = getattr(exc, "code", "")
                    if error_code == "screening_job_active":
                        active_id = self.service.active_id()
                        active_job = (
                            self.service.store.job(active_id) if active_id else None
                        )
                        reply = (
                            self._progress_reply(active_job)
                            if active_job
                            else "已有筛选任务正在进行，本次没有另起任务。"
                        )
                        assistant = self._new_message(
                            "assistant",
                            reply,
                            job_id=(str(active_job.get("id", "")) or None)
                            if active_job
                            else None,
                        )
                        self._append_and_save(state, assistant)
                        return {"messages": self.history(), "job": active_job}

                    reply = self._start_failure_reply(str(error_code))
                    if protected_requested:
                        reply = self._protected_notice() + " " + reply
                    assistant = self._new_message("assistant", reply)
                    self._append_and_save(state, assistant)
                    return {"messages": self.history(), "job": None}

                state["last_criteria"] = criteria.model_dump()
                job_id = str(started_job.get("id", ""))
                reply = self._started_reply(criteria, folders)
                if protected_requested:
                    reply += " 本次筛选没有使用年龄、性别、民族、婚育、健康或宗教等受保护属性。"
                assistant = self._new_message("assistant", reply, job_id=job_id or None)
                if job_binding:
                    state["assist_job"] = _assist_job.observe(job_binding, started_job)
                self._append_and_save(state, assistant)
                return {
                    "messages": self.history(),
                    "job": started_job,
                    **({"assist_job": state["assist_job"]} if job_binding else {}),
                }

            # Non-start model replies cannot claim that a task succeeded.
            if _SUCCESS_CLAIMS.search(model_reply) or _PROTECTED_TERMS.search(
                model_reply
            ):
                model_reply = (
                    "你可以补充居住区域、期望月薪范围或邮件文件夹；本次尚未启动筛选。"
                )
            if _PROTECTED_TERMS.search(message):
                reply = self._protected_notice()
            elif action == "clarify":
                reply = "尚未启动筛选。" + (model_reply or "请补充必要的岗位筛选条件。")
            else:
                reply = model_reply or "可以描述筛选条件，或询问当前任务进度。"
            assistant = self._new_message("assistant", reply)
            self._append_and_save(state, assistant)
            return {
                "messages": self.history(),
                "job": job
                if job and job.get("status") in {"queued", "running"}
                else None,
            }

    def _project_query(
        self, message: str, context: dict[str, str] | None
    ) -> tuple[str, str | None, Period] | None:
        assert self.projects is not None
        account = self.service.store.config(ACCOUNT)
        specs = self.projects.specs(account) if account else {}
        names = [
            code
            for code, p in specs.items()
            if p.name in message
            or re.search(
                rf"(?<![a-zA-Z0-9_-]){re.escape(code)}(?![a-zA-Z0-9_-])", message, re.I
            )
        ]
        current = (context or {}).get("project_code")
        if (
            not names
            and not re.search(
                r"项目|专用邮箱|周报|日报|到期|延期|项目风险|日历|日程|待办|自动跟踪",
                message,
            )
            and not (
                current
                and re.search(
                    r"进展|进度|汇总|风险|待办|跟进|承诺|报告|事项|变化", message
                )
            )
        ):
            return None
        period: Period = (
            "day"
            if re.search("今天|今日|日报", message)
            else "week"
            if re.search("本周|周报|这周", message)
            else "all"
        )
        if (
            not names
            and not re.search("专用邮箱", message)
            and (not specs or re.search("日历|日程|个人邮箱|自动跟踪", message))
        ):
            view = self.projects.tracker.dashboard()
            if "tracking" in view:
                report = view.get("discovery", {})
                groups = report.get("groups", [])
                today = datetime.now(BUSINESS_TZ).date()
                if re.search("日历|日程", message):
                    count = sum(
                        e["day"] == today.isoformat() for e in report.get("events", [])
                    )
                    due = sum(
                        t.get("due") == today.isoformat() and not t["done"]
                        for g in groups
                        for t in g.get("tasks", [])
                    )
                    return (
                        f"已打开项目日历。今天有 {count} 项本地日程、{due} 项到期待办。",
                        None,
                        period,
                    )
                if not groups:
                    return (
                        "请在项目汇总页查看自动跟踪状态，当前还没有识别到项目。",
                        None,
                        period,
                    )
                if self.personal and report.get("events") is not None:
                    from local_host.workday import enrich

                    enrich(self.personal, report)
                    agenda = report["agenda"]
                    if re.search("周报|近七天", message) and agenda["week"]:
                        return "近七天进展\n" + agenda["week"], None, period
                    if re.search("日报|今日摘要", message) and agenda["summary"]:
                        return agenda["summary"] + "\n" + agenda["risk"], None, period
                    if re.search("待办|到期|跟进事项", message):
                        ranked_tasks = [
                            (g, t) for g in groups for t in g["tasks"] if not t["done"]
                        ]
                        ranked_tasks.sort(
                            key=lambda item: agenda["meta"][item[1]["id"]]["rank"]
                        )
                        items = [
                            g["name"]
                            + " · "
                            + ("预计 " if t["estimated"] else "")
                            + (t["due"] or "日期未定")
                            + "　"
                            + t["text"]
                            for g, t in ranked_tasks
                        ]
                        return (
                            ("\n".join(items[:8]) or "目前没有未完成待办。"),
                            None,
                            period,
                        )
                start = (
                    today - timedelta(days=today.weekday())
                    if period == "week"
                    else today
                )
                rows: list[str] = []
                for group in groups:
                    tasks = [t for t in group.get("tasks", []) if not t["done"]]
                    if re.search("待办|到期|跟进事项", message):
                        rows.extend(
                            group["name"]
                            + " · "
                            + ("预计 " if t["estimated"] else "")
                            + (t["due"] or "日期未定")
                            + "　"
                            + t["text"]
                            for t in tasks
                        )
                    elif (
                        period == "all"
                        or start.isoformat() <= group["latest"] <= today.isoformat()
                    ):
                        rows.append(group["name"] + "　" + group["status"])
                return (
                    "根据当前邮箱的可见往来，"
                    + report["summary"]
                    + "。\n"
                    + ("\n".join(rows[:10]) or "本期未识别到对应事项。"),
                    None,
                    period,
                )
        if not specs:
            return (
                "请在右侧连接项目专用邮箱并添加项目。个人邮箱和发件设置会保持不变。",
                None,
                period,
            )
        if len(names) > 1:
            return "请一次查看一个项目，右侧可切换项目和报告周期。", None, period
        if not names and re.search(r"(?<![A-Za-z0-9])[A-Za-z]+-\d+", message):
            return "未找到对应项目，请核对项目编号。", None, period
        code = (
            names[0]
            if names
            else (current or "")
            if current in specs
            else next(iter(specs))
        )
        if not names and len(specs) > 1 and re.search("哪些|所有|全部|各个", message):
            rows = []
            for key in specs:
                report = self.projects.report(key, period)
                issues = sum(bool(x["risk"] or x["due_check"]) for x in report["items"])
                rows.append(
                    f"{key} 有 {issues} 项风险或到期提醒，{len(report['pending'])} 项待确认"
                )
            return "按本机已收录的邮件统计。" + "。".join(rows), code, period
        report = self.projects.report(code, period)
        n_due = sum(bool(x["due_check"]) for x in report["items"])
        pending = len(report["pending"])
        title = {"day": "日报", "week": "周报", "all": "跟踪汇总"}[period]
        n_changed = len({event["topic"].casefold() for event in report["changes"]})
        reply = f"{code} 的{title}已在右侧展开。{n_changed} 个事项有变化，{pending} 项待确认，{n_due} 项到期待核实。"
        if re.search("到期|延期|风险|跟进", message):
            reminders = [
                item
                for item in report["items"]
                if not item["closed"] and (item["risk"] or item["due_check"])
            ]
            if reminders:
                reply += (
                    " 需跟进 "
                    + "、".join(item["topic"] for item in reminders[:6])
                    + "。"
                )
            else:
                reply += " 已确认的事项中暂无风险或到期提醒。"
        if report["coverage"]["incomplete"]:
            reply += " 邮件覆盖尚不完整。"
        return reply, code, period

    def _load_state(self) -> dict[str, Any]:
        saved = self.conversations.current()
        raw_messages = saved.get("messages", []) if isinstance(saved, dict) else []
        messages: list[ChatMessage] = []
        if isinstance(raw_messages, list):
            scope = None
            for item in raw_messages[-_MAX_HISTORY_MESSAGES:]:
                if not isinstance(item, dict) or item.get("role") not in {
                    "user",
                    "assistant",
                }:
                    continue
                content = item.get("content")
                created_at = item.get("created_at")
                if not isinstance(content, str) or not isinstance(created_at, str):
                    continue
                record: ChatMessage = {
                    "id": str(item.get("id") or uuid4()),
                    "role": item["role"],
                    "content": content[
                        : _MAX_ANSWER_CHARS
                        if item["role"] == "assistant"
                        else _MAX_MESSAGE_CHARS
                    ],
                    "created_at": created_at,
                }
                if isinstance(item.get("job_id"), str) and item["job_id"]:
                    record["job_id"] = item["job_id"]
                if isinstance(item.get("outbox_id"), str) and item["outbox_id"]:
                    record["outbox_id"] = item["outbox_id"]
                if isinstance(item.get("organize_id"), str) and item["organize_id"]:
                    record["organize_id"] = item["organize_id"]
                if item.get("mail_sources"):
                    record["mail_sources"] = item["mail_sources"]
                if item.get("mail_scope"):
                    record["mail_scope"] = item["mail_scope"]
                    if item.get("steps"):
                        record["steps"] = item["steps"]
                        if item.get("resolution"):
                            record["resolution"] = item["resolution"]
                if isinstance(item.get("run_id"), str):
                    record["run_id"] = item["run_id"]
                if isinstance(item.get("action_receipts"), list):
                    record["action_receipts"] = item["action_receipts"]
                for field in ("goal_report", "continuation"):
                    if isinstance(item.get(field), dict):
                        record[field] = item[field]
                if item.get("project_query") is True:
                    record["project_query"] = True
                if item.get("greeting") is True:
                    record["greeting"] = True
                if item.get("tracking_scope"):
                    if scope is None and self.projects:
                        scope = self.projects.tracker.scope()
                    if scope is None or item["tracking_scope"] != scope:
                        continue
                    record["tracking_scope"] = scope
                messages.append(record)
        last_criteria = saved.get("last_criteria") if isinstance(saved, dict) else None
        return {
            **saved,
            "_key": self.conversations.key(),
            "messages": messages,
            "last_criteria": last_criteria if isinstance(last_criteria, dict) else None,
            "last_view": saved.get("last_view"),
            "last_outbox_id": saved.get("last_outbox_id"),
        }

    def _save_state(self, state: dict[str, Any]) -> None:
        self._trim_history(state)
        if (
            state["_key"] != self.conversations.key()
            or state["thread_id"] != self.conversations.current()["thread_id"]
        ):
            raise ScreeningChatError("chat_thread_changed")
        self.service.store.set_config(
            state["_key"], {k: v for k, v in state.items() if k != "_key"}
        )

    def _append_and_save(self, state: dict[str, Any], message: ChatMessage) -> None:
        state["messages"].append(message)
        self._save_state(state)

    @staticmethod
    def _trim_history(state: dict[str, Any]) -> None:
        state["messages"] = state["messages"][-_MAX_HISTORY_MESSAGES:]

    @staticmethod
    def _new_message(
        role: Literal["user", "assistant"],
        content: str,
        *,
        job_id: str | None = None,
        outbox_id: str | None = None,
    ) -> ChatMessage:
        item: ChatMessage = {
            "id": str(uuid4()),
            "role": role,
            "content": content[
                : _MAX_ANSWER_CHARS if role == "assistant" else _MAX_MESSAGE_CHARS
            ],
            "created_at": datetime.now(UTC).isoformat(),
        }
        if job_id:
            item["job_id"] = job_id
        if outbox_id:
            item["outbox_id"] = outbox_id
        return item

    def _available_folders(self) -> list[dict[str, str]]:
        account = self.service.store.config("account") or {}
        raw_folders = account.get("folders", []) if isinstance(account, dict) else []
        folders: list[dict[str, str]] = []
        if isinstance(raw_folders, list):
            for item in raw_folders:
                if not isinstance(item, dict):
                    continue
                name, folder_ref = item.get("name"), item.get("folder_ref")
                if isinstance(name, str) and isinstance(folder_ref, str) and folder_ref:
                    folders.append({"name": name[:200], "folder_ref": folder_ref})
        return folders

    @staticmethod
    def _previous_criteria(
        saved: dict[str, Any] | None, folders: list[dict[str, str]]
    ) -> dict[str, Any]:
        if saved:
            cleaned = {
                key: value for key, value in saved.items() if key in _ALLOWED_CRITERIA
            }
            if "folders" in cleaned:
                cleaned["folders"] = ScreeningChat._map_folders(
                    cleaned["folders"], folders
                )
            try:
                return cast(
                    dict[str, Any], Criteria.model_validate(cleaned).model_dump()
                )
            except (ValidationError, TypeError, ValueError):
                pass

        default = cast(dict[str, Any], Criteria().model_dump())
        inbox = next(
            (
                item["folder_ref"]
                for item in folders
                if item["name"].casefold() == "inbox"
                or item["folder_ref"].casefold() == "inbox"
            ),
            None,
        )
        default["folders"] = [inbox] if inbox else []
        return default

    @staticmethod
    def _map_folders(value: Any, folders: list[dict[str, str]]) -> Any:
        if not isinstance(value, list):
            return value
        aliases = {item["name"].casefold(): item["folder_ref"] for item in folders}
        allowed = {item["folder_ref"] for item in folders}
        mapped: list[Any] = []
        for folder in value:
            if isinstance(folder, str) and folder not in allowed:
                folder = aliases.get(folder.casefold(), folder)
            mapped.append(folder)
        return mapped

    def _current_job(
        self, state: dict[str, Any], context: dict[str, str] | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        job_id = (context or {}).get("job_id")
        if not job_id and not state.get("isolated"):
            job_id = self.service.active_id()
        if not job_id:
            job_id = next(
                (
                    message.get("job_id")
                    for message in reversed(state["messages"])
                    if message.get("role") == "assistant" and message.get("job_id")
                ),
                None,
            )
        job = self.service.store.job(job_id) if job_id else None
        if not job and (context or {}).get("job_id"):
            # Never substitute another account's latest job for an explicit selection.
            return None, None
        if not job and not state.get("isolated"):
            jobs = self.service.store.jobs()
            job = jobs[0] if jobs and isinstance(jobs[0], dict) else None
        return job, self._safe_job_summary(job) if job else None

    @staticmethod
    def _safe_job_summary(job: dict[str, Any]) -> dict[str, Any]:
        raw_progress = job.get("progress")
        progress = (
            cast(dict[str, Any], raw_progress) if isinstance(raw_progress, dict) else {}
        )
        group_names = {
            "优先沟通",
            "薪资需要协商",
            "成本经验待确认",
            "薪资或工作形式待确认",
            "居住区待确认",
            "薪资高于预算",
            "现居地与条件不同",
            "其他邮件",
            "读取或分析待重试",
        }
        counts = Counter(
            result.get("group")
            for result in job.get("results", [])
            if isinstance(result, dict) and result.get("group") in group_names
        )
        safe_progress: dict[str, Any] = {}
        for field in ("stage", "scanned", "total", "processed", "candidates"):
            value = progress.get(field)
            if field == "stage" and isinstance(value, str):
                safe_progress[field] = value[:100]
            elif field != "stage" and (isinstance(value, int) or value is None):
                safe_progress[field] = value
        return {
            "status": ScreeningChat._status_label(str(job.get("status", "unknown"))),
            "progress": safe_progress,
            "groups": dict(counts),
        }

    def _model_payload(
        self,
        messages: list[ChatMessage],
        *,
        folders: list[dict[str, str]],
        previous_criteria: dict[str, Any],
        current_job: dict[str, Any] | None,
        protected_requested: bool,
    ) -> dict[str, Any]:
        conversation = [
            {"role": item["role"], "content": item["content"]}
            for item in messages[-_MODEL_CONTEXT_MESSAGES:]
        ]
        payload: dict[str, Any] = {
            "messages": conversation,
            "available_folders": folders[:_MAX_FOLDER_OPTIONS],
            "previous_criteria": previous_criteria,
            "current_job": current_job,
            "protected_attribute_requested": protected_requested,
        }
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        while len(serialized) > _MODEL_PAYLOAD_CHARS and len(conversation) > 1:
            conversation.pop(0)
            serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        while (
            len(serialized) > _MODEL_PAYLOAD_CHARS
            and len(payload["available_folders"]) > 1
        ):
            payload["available_folders"].pop()
            serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(serialized) > _MODEL_PAYLOAD_CHARS:
            # A single 2,000-character user message plus the bounded job and
            # folder context should fit; fail clearly if persisted data is corrupt.
            raise ScreeningChatError("chat_context_too_large")
        return payload

    @staticmethod
    def _read_model_output(
        output: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any], str, set[str]]:
        if set(output) != {"action", "criteria", "reply"}:
            return None, {}, "", set()
        action = output.get("action")
        raw_criteria = output.get("criteria")
        reply = output.get("reply")
        if action not in {"start", "clarify", "explain"}:
            return None, {}, "", set()
        if not isinstance(raw_criteria, dict) or not isinstance(reply, str):
            return None, {}, "", set()
        extra = set(raw_criteria) - _ALLOWED_CRITERIA
        return action, raw_criteria, reply[:_MAX_MODEL_REPLY_CHARS], extra

    @staticmethod
    def _criteria(
        raw: dict[str, Any],
        previous: dict[str, Any],
        folders: list[dict[str, str]],
    ) -> Criteria | None:
        if set(raw) - _ALLOWED_CRITERIA:
            return None
        merged = {**previous, **raw}
        merged["folders"] = ScreeningChat._map_folders(merged.get("folders"), folders)
        try:
            return Criteria.model_validate(merged)
        except (ValidationError, TypeError, ValueError):
            return None

    @staticmethod
    def _protected_notice() -> str:
        return (
            "我不会按年龄、性别、民族、婚育或健康等受保护属性筛选。"
            "可以继续按居住区域、月薪范围、岗位技能和邮件文件夹整理。"
        )

    @staticmethod
    def _progress_reply(job: dict[str, Any]) -> str:
        raw_progress = job.get("progress")
        progress = (
            cast(dict[str, Any], raw_progress) if isinstance(raw_progress, dict) else {}
        )
        status = ScreeningChat._status_label(str(job.get("status", "running")))
        scanned = progress.get("scanned", 0)
        processed = progress.get("processed", 0)
        candidates = progress.get("candidates", 0)
        if not isinstance(scanned, int):
            scanned = 0
        if not isinstance(processed, int):
            processed = 0
        if not isinstance(candidates, int):
            candidates = 0
        return (
            f"筛选{status}：已扫描 {scanned} 封，发现候选 {candidates} 份，"
            f"已分析 {processed}/{candidates} 份。"
        )

    @staticmethod
    def _status_label(status: str) -> str:
        labels = {
            "queued": "已排队",
            "running": "正在进行",
            "completed": "已完成",
            "partial": "部分完成",
            "cancelled": "已取消",
            "interrupted": "已中断",
            "failed": "已失败",
        }
        return labels.get(status, "状态未知")

    @staticmethod
    def _started_reply(
        criteria: Criteria, available_folders: list[dict[str, str]]
    ) -> str:
        folder_names = {item["folder_ref"]: item["name"] for item in available_folders}
        friendly_folders = []
        for folder_ref in criteria.folders:
            name = folder_names.get(folder_ref)
            if name and name.casefold() == "inbox":
                name = "收件箱"
            elif folder_ref.casefold() == "inbox":
                name = "收件箱"
            friendly_folders.append(name or "所选文件夹")
        folders = "、".join(friendly_folders) or "收件箱"
        return (
            "已启动简历筛选。"
            f"条件：{criteria.residence}，月薪 {criteria.salary_min}-{criteria.salary_max} 元，"
            f"岗位技能：{criteria.skill}，文件夹：{folders}。"
        )

    @staticmethod
    def _start_failure_reply(code: str) -> str:
        if code == "mailbox_not_connected":
            return "邮箱尚未连接，本次没有启动筛选。请先连接邮箱后重试。"
        if code == "folder_not_available":
            return "所选文件夹当前不可用，本次没有启动筛选。请重新选择已连接的文件夹。"
        if code.startswith("model_gateway_"):
            return "模型服务检查未通过，本次没有启动筛选。请检查模型服务配置后重试。"
        return "筛选未能启动，本次没有创建任务。请检查邮箱、文件夹和模型服务后重试。"
