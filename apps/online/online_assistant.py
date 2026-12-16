"""Private, encrypted workspaces and incremental, evidence-backed project tracking."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from mailhub.domain import ConnectionStatus
from mailhub.persistence.sqlalchemy import SqlAlchemyMailRepository, connections
from mailhub.persistence.sqlalchemy import messages as mail_messages
from pilot_gateway import PilotGateway, _redact, _unique_object
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, text
from zhiziagent_core_sdk import PlatformPrincipal

State = dict[str, Any]
_ID = r"^[a-f0-9]{32}$"
_REMINDER_LIMIT = 100


class _Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=200)
    todos: list[str] = Field(max_length=8)
    sources: list[str] = Field(min_length=1, max_length=50)


class _Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    project_id: str = Field(pattern=_ID)
    title: str = Field(min_length=1, max_length=100)
    due_at: str = Field(
        pattern=(
            r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?"
            r"(Z|[+-][0-9]{2}:[0-5][0-9])$"
        )
    )


def _schedule(data: State, value: str) -> None:
    try:
        item = _Schedule.model_validate(json.loads(value, object_pairs_hook=_unique_object))
        if not item.title.isprintable():
            raise ValueError
        due = datetime.fromisoformat(item.due_at).astimezone(UTC).isoformat()
    except (ValueError, OverflowError, RecursionError):
        raise HTTPException(422, "mailhub_reminder_invalid") from None
    if not any(project["id"] == item.project_id for project in data["projects"].values()):
        raise HTTPException(404, "mailhub_project_missing")
    reminders = data["reminders"]
    title_key = " ".join(item.title.split()).casefold()
    if any(
        row["project_id"] == item.project_id
        and row["due_at"] == due
        and " ".join(row["title"].split()).casefold() == title_key
        for row in reminders
    ):
        raise HTTPException(409, "mailhub_reminder_duplicate")
    if len(reminders) >= _REMINDER_LIMIT:
        raise HTTPException(409, "mailhub_reminder_limit")
    reminders.append(
        {"id": uuid4().hex, "project_id": item.project_id, "title": item.title, "due_at": due}
    )
    reminders.sort(key=lambda row: row["due_at"])


def _prune_reminders(data: State) -> None:
    # Legacy encrypted workspaces predate reminders. Only keep entries whose
    # original project still exists, even if a new project reuses its name.
    projects = {p["id"] for p in data["projects"].values()}
    data["reminders"] = [r for r in data.get("reminders", []) if r["project_id"] in projects]


def _unique(items: list[str]) -> list[str]:
    by_name: dict[str, str] = {}
    for item in items:
        by_name.setdefault("".join(item.split()).casefold(), item)
    return list(by_name.values())


def _merge(data: State, findings: list[dict], refs: dict[str, str]) -> None:
    """Resolve transient IDs locally. A failed batch must never advance the cursor."""
    projects = data["projects"]
    try:
        if len(findings) > 50:
            raise ValueError
        for raw in findings:
            item = _Finding.model_validate(raw)
            if not set(item.sources) <= refs.keys() or any(
                not 0 < len(todo) <= 100 for todo in item.todos
            ):
                raise ValueError
            name = _redact(item.name)
            summary = _redact(item.summary)
            todos = [_redact(todo) for todo in item.todos]
            if not all([name, summary, *todos]):
                raise ValueError
            key = "".join(name.split()).casefold()
            project = projects.pop(key, None) or {"id": uuid4().hex, "name": name, "updates": []}
            project["updates"].append(
                {"summary": summary, "todos": todos, "ids": [refs[r] for r in item.sources]}
            )
            project["updates"] = project["updates"][-20:]
            projects[key] = project
        data["projects"] = dict(list(projects.items())[-50:])
        _prune_reminders(data)
    except (ValidationError, ValueError):
        raise HTTPException(503, "mailhub_gateway_invalid_result") from None


def _ids(project: dict) -> list[str]:
    return list(dict.fromkeys(mid for u in reversed(project["updates"]) for mid in u["ids"]))


def _project(project: dict, subjects: dict[str, str]) -> dict:
    updates = list(reversed(project["updates"]))
    return {
        "id": project["id"],
        "name": project["name"],
        "summary": "；".join(_unique([u["summary"] for u in updates])),
        "todos": _unique([t for u in updates for t in u["todos"]]),
        "sources": [{"message_id": mid, "subject": subjects[mid]} for mid in _ids(project)],
    }


def _view(data: State, subjects: dict[str, str]) -> State:
    return {
        "tracking": data["tracking"],
        "memories": data["memories"],
        "chat": data["chat"],
        "reminders": data["reminders"],
        "projects": [_project(p, subjects) for p in reversed(data["projects"].values())],
    }


def _context(data: State, recent: dict[str, str]) -> dict:
    evidence: dict[str, dict[str, object]] = {
        str(i): {"label": "邮件主题：" + s} for i, s in enumerate(recent.values(), 1)
    }
    # Prioritize the most recent records within the coordinator's context window.
    for i, row in enumerate(reversed(data["memories"]), 1):
        evidence[f"m{i}"] = {"label": "本人记忆：" + _redact(row["text"], 500)}
    for i, project in enumerate(reversed(list(data["projects"].values())[-20:]), 1):
        updates = list(reversed(project["updates"]))
        evidence[f"p{i}"] = {
            "label": "项目线索：" + project["name"],
            "summary": "；".join(_unique([u["summary"] for u in updates]))[:200],
            "todos": _unique([t for u in updates for t in u["todos"]])[:3],
        }
    return {
        "evidence": evidence,
        "conversation": [
            {"role": row["role"], "text": _redact(row["text"][:500], 500)}
            for row in data["chat"][len(data["chat"]) - data.get("context_size", 0) :]
        ],
    }


class OnlineAssistant:
    def __init__(
        self,
        repo: SqlAlchemyMailRepository,
        gateway: PilotGateway,
        key: bytes,
        *,
        reader: SqlAlchemyMailRepository | None = None,
    ):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        if len(key) != 32:
            raise ValueError("mailhub_assistant_key_invalid")
        material = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=b"mailhub/online/assistant/v1"
        ).derive(key)
        self._cipher = AESGCM(material)
        self._repo = repo
        self._reader = reader or repo
        self._gateway = gateway
        self._refreshing: set[tuple[str, str]] = set()

    async def check_ready(self) -> None:
        async with self._repo.engine.connect() as conn:
            safe = await conn.scalar(
                text(
                    "SELECT current_user = 'mailhub_sync' "
                    "AND row_security_active('mail_assistant_state'::regclass) "
                    "AND t.relforcerowsecurity AND t.relowner <> r.oid "
                    "AND EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = t.oid "
                    "            AND polname = 'mailhub_assistant_owner') "
                    "AND has_table_privilege('mail_assistant_state', 'SELECT') "
                    "AND has_table_privilege('mail_assistant_state', 'INSERT') "
                    "AND has_column_privilege('mail_assistant_state', 'revision', 'UPDATE') "
                    "AND has_column_privilege('mail_assistant_state', 'payload', 'UPDATE') "
                    "AND NOT has_table_privilege('mail_assistant_state', 'DELETE,TRUNCATE')"
                    " FROM pg_class t, pg_roles r "
                    "WHERE r.rolname = current_user AND t.oid = 'mail_assistant_state'::regclass"
                )
            )
            if not safe:
                raise HTTPException(503, "mailhub_database_not_ready")

    @staticmethod
    def _scope(user: PlatformPrincipal) -> dict[str, str]:
        if (
            not user.tenant_id
            or not user.user_id
            or "mailhub" not in user.apps
            or not {"mail.read", "mail.*", "*"}.intersection(user.permissions)
        ):
            raise HTTPException(403, "mail_read_required")
        return {"tenant_id": user.tenant_id, "subject_id": user.user_id}

    async def _load(self, user: PlatformPrincipal) -> tuple[int, State]:
        from cryptography.exceptions import InvalidTag

        scope = self._scope(user)
        async with self._repo._connect(**scope) as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT revision, payload FROM mail_assistant_state "
                        "WHERE tenant_id=:tenant_id AND subject_id=:subject_id"
                    ),
                    scope,
                )
            ).first()
        if row is None:
            return 0, {
                "tracking": False,
                "memories": [],
                "chat": [],
                "chat_ids": [],
                "context_size": 0,
                "projects": {},
                "seen": [],
            }
        aad = json.dumps([scope, row.revision]).encode()
        try:
            return row.revision, json.loads(
                self._cipher.decrypt(row.payload[:12], row.payload[12:], aad)
            )
        except (InvalidTag, ValueError):
            raise HTTPException(503, "mailhub_assistant_state_unavailable") from None

    async def _save(self, user: PlatformPrincipal, revision: int, data: State) -> None:
        # No database transaction or connection spans a model request. The revision
        # fence also stops an old answer or scheduled refresh undoing a clear/pause.
        scope = self._scope(user)
        nonce = os.urandom(12)
        aad = json.dumps([scope, revision + 1]).encode()
        payload = nonce + self._cipher.encrypt(nonce, json.dumps(data).encode(), aad)
        query = (
            "UPDATE mail_assistant_state SET revision=revision+1, payload=:payload "
            "WHERE tenant_id=:tenant_id AND subject_id=:subject_id AND revision=:revision"
            if revision
            else "INSERT INTO mail_assistant_state (tenant_id, subject_id, revision, payload) "
            "VALUES (:tenant_id, :subject_id, 1, :payload) ON CONFLICT DO NOTHING"
        )
        async with self._repo._begin(**scope) as conn:
            result = await conn.execute(
                text(query + " RETURNING revision"),
                {**scope, "revision": revision, "payload": payload},
            )
            if result.scalar_one_or_none() is None:
                raise HTTPException(409, "mailhub_assistant_changed")

    async def _subjects(self, user: PlatformPrincipal, ids: set[str]) -> dict[str, str]:
        if not ids:
            return {}
        m, c = mail_messages.c, connections.c
        query = (
            select(m.message_id, m.subject)
            .join(connections, c.connection_id == m.connection_id)
            .where(
                m.tenant_id == user.tenant_id,
                c.tenant_id == user.tenant_id,
                c.subject_id == user.user_id,
                c.status == ConnectionStatus.ACTIVE.value,
                m.message_id.in_([UUID(mid) for mid in ids]),
            )
        )
        async with self._reader._connect(**self._scope(user)) as conn:
            rows = await conn.execute(query)
            return {str(row.message_id): s for row in rows if (s := _redact(row.subject))}

    async def _read(
        self, user: PlatformPrincipal, recent: dict[str, str]
    ) -> tuple[int, State, dict]:
        revision, data = await self._load(user)
        ids = set(recent).union(data["chat_ids"])
        for project in data["projects"].values():
            ids.update(_ids(project))
        subjects = await self._subjects(user, ids)
        if any(subjects.get(mid) != title for mid, title in recent.items()):
            raise HTTPException(409, "mail_selection_changed")
        # Later turns and project names may depend on earlier mail, even without
        # quoting it. Fail closed for the entire affected thread or project.
        if not set(data["chat_ids"]) <= subjects.keys():
            data["chat"] = []
            data["chat_ids"] = []
            data["context_size"] = 0
        for key, project in list(data["projects"].items()):
            if not set(_ids(project)) <= subjects.keys():
                del data["projects"][key]
                removed = set(_ids(project))
                data["seen"] = [mid for mid in data["seen"] if mid not in removed]
        _prune_reminders(data)
        return revision, data, subjects

    async def state(self, user: PlatformPrincipal) -> State:
        _, data, subjects = await self._read(user, {})
        return _view(data, subjects)

    async def act(
        self,
        user: PlatformPrincipal,
        action: str,
        text: str,
        messages: list[dict],
        recheck: Callable[[], Awaitable[None]],
    ) -> State:
        # One refresh per user in this worker. Clear, pause and revoke stay
        # available while the gateway is busy. Cross-worker writes use revision.
        owner = (user.tenant_id, user.user_id)
        refresh = action in {"track", "update", "tick"}
        if refresh:
            if owner in self._refreshing:
                raise HTTPException(409, "mailhub_assistant_busy")
            self._refreshing.add(owner)
        try:
            return await self._apply(user, action, text, messages, recheck)
        finally:
            if refresh:
                self._refreshing.discard(owner)

    async def _apply(
        self,
        user: PlatformPrincipal,
        action: str,
        text: str,
        messages: list[dict],
        recheck: Callable[[], Awaitable[None]],
    ) -> State:
        recent = {
            str(row["message_id"]): title
            for row in messages[:50]
            if (title := _redact(row["subject"]))
        }
        revision, data, subjects = await self._read(user, recent)
        value = text.strip()
        if action in {"remember", "ask"} and (
            not value or len(value) > (500 if action == "remember" else 2000)
        ):
            raise HTTPException(422, "mailhub_assistant_text_invalid")
        if action == "schedule":
            _schedule(data, value)
        elif action == "dismiss":
            if not re.fullmatch(_ID, value):
                raise HTTPException(422, "mailhub_reminder_invalid")
            kept = [r for r in data["reminders"] if r["id"] != value]
            if len(kept) == len(data["reminders"]):
                raise HTTPException(404, "mailhub_reminder_missing")
            data["reminders"] = kept
        elif action == "remember":
            if not any(row["text"] == value for row in data["memories"]):
                if len(data["memories"]) >= 50:
                    raise HTTPException(409, "mailhub_memory_limit")
                data["memories"].append({"id": uuid4().hex, "text": value})
        elif action == "forget":
            kept = [row for row in data["memories"] if row["id"] != value]
            if len(kept) == len(data["memories"]):
                raise HTTPException(404, "mailhub_memory_missing")
            data["memories"] = kept
            # Older answers can quote the forgotten preference. Keep the chat
            # visible, but never replay those turns into a later model request.
            data["context_size"] = 0
        elif action == "clear":
            data["chat"] = []
            data["chat_ids"] = []
            data["context_size"] = 0
        elif action == "pause":
            data["tracking"] = False
        elif action == "ask":
            await recheck()
            answer = await self._gateway.answer(user, _redact(value, 2000), _context(data, recent))
            data["chat"] = data["chat"][-38:] + [
                {"role": "user", "text": value},
                {"role": "assistant", "text": answer},
            ]
            data["chat_ids"] = list(subjects)
            data["context_size"] = min(8, data.get("context_size", 0) + 2)
        elif action in {"track", "update", "tick"}:
            if action == "tick" and not data["tracking"]:
                return _view(data, subjects)
            if action == "track":
                data["tracking"] = True
            new = [mid for mid in recent if mid not in data["seen"]]
            if new:
                refs = {str(i): mid for i, mid in enumerate(new, 1)}
                existing = [
                    {"name": p["name"], "summary": p["updates"][-1]["summary"]}
                    for p in data["projects"].values()
                ]
                await recheck()
                findings = await self._gateway.identify(
                    user, {r: recent[mid] for r, mid in refs.items()}, existing
                )
                _merge(data, findings, refs)
                older = [mid for mid in data["seen"] if mid not in recent]
                data["seen"] = (older + list(recent))[-1000:]
            elif action != "track":
                await recheck()
                return _view(data, subjects)
        else:
            raise HTTPException(422, "mailhub_assistant_action_invalid")

        await recheck()
        if await self._subjects(user, set(subjects)) != subjects:
            raise HTTPException(409, "mail_selection_changed")
        await self._save(user, revision, data)
        return _view(data, subjects)
