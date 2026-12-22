"""Account-scoped conversations. Only the active thread enters the chat pipeline."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from local_host.resume_screening import cache_key
from local_host.screening_store import ScreeningStore

LEGACY = "resume_screening_chat"
View = Literal["projects", "outbox", "screening", "organize", "assistant", "mailbox"]


class ConversationError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class ConversationAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    action: Literal[
        "new", "view", "clear", "reveal", "open", "rename", "pin", "archive", "delete"
    ]
    current: str = Field(pattern=r"^[0-9a-f]{32}$")
    target: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    view: View | None = None
    title: str | None = Field(
        default=None, min_length=1, max_length=72, pattern=r"^[^\r\n]+$"
    )
    enabled: bool | None = None
    keep_empty: bool = False
    native_trial: bool = False


def _fresh(view: View | None = None) -> dict[str, Any]:
    from local_host.ai import e7_default

    return {
        "frontdesk_engine": "e7" if e7_default() else "legacy",
        "thread_id": uuid4().hex,
        "created": datetime.now(UTC).isoformat(),
        "messages": [],
        "last_view": view,
        "isolated": True,
    }


def hidden_count(state: dict[str, Any]) -> int:
    marker = state.get("hidden_through")
    if marker:
        for index, message in enumerate(state["messages"]):
            if message["id"] == marker:
                return index + 1
    return 0


def describe(state: dict[str, Any]) -> dict[str, Any]:
    messages = state.get("messages", [])
    first = next((m["content"] for m in messages if m.get("role") == "user"), "")
    last = messages[-1] if messages else {}
    return {
        "id": state["thread_id"],
        "title": state.get("title") or " ".join(first.split())[:40] or "新对话",
        "updated_at": last.get("created_at") or state["created"],
        "count": len(messages),
        "hidden": hidden_count(state),
        "pinned": bool(state.get("pinned")),
        "archived": bool(state.get("archived")),
        "view": state.get("last_view"),
    }


class Conversations:
    def __init__(self, store: ScreeningStore):
        self.store = store

    def replace_current(
        self, key: str, before: dict, after: dict, check: Callable[[], bool]
    ) -> None:
        """Claim or finish a read continuation only against its exact encrypted conversation."""
        if not self.store.set_config_if(
            key, after, lambda old: old == before and key == self.key() and check()
        ):
            raise ConversationError("chat_thread_changed")

    def key(self) -> str:
        account = self.store.config("account") or {}
        if not account.get("credential_ref"):
            return LEGACY
        return (
            LEGACY
            + ":"
            + cache_key(
                account.get("workspace_ref") or account["credential_ref"],
                account["email_address"].casefold(),
            )
        )

    def current(self) -> dict[str, Any]:
        key = self.key()
        state = self.store.config(key)
        if state is None and key != LEGACY:
            # Import the pre-thread workspace only once, for the connected mailbox.
            legacy = self.store.config(LEGACY)
            if legacy and legacy.get("messages") and not legacy.get("thread_id"):
                state = {
                    **legacy,
                    "thread_id": uuid4().hex,
                    "created": datetime.now(UTC).isoformat(),
                }
                # Before view persistence, screening results carried only a job id.
                if not state.get("last_view"):
                    for message in reversed(state["messages"]):
                        if message.get("project_query"):
                            state["last_view"] = "projects"
                        elif message.get("outbox_id"):
                            state["last_view"] = "outbox"
                        elif message.get("job_id"):
                            state["last_view"] = "screening"
                        else:
                            continue
                        break
                self.store.update_configs({key: state, LEGACY: None})
        if not state or not state.get("thread_id"):
            state = {**_fresh(), "isolated": False, **(state or {})}
            self.store.set_config(key, state)
        elif not any(
            state.get(k)
            for k in (
                "frontdesk_engine",
                "native_trial",
                "native_log",
                "messages",
                "writing_task",
            )
        ):
            # An unused tab left open across an upgrade has no planner history.
            # Persist on the first normal save, never rewrite history on read.
            from local_host.ai import e7_default

            if e7_default():
                state["frontdesk_engine"] = "e7"
        return state

    def _all(self, key: str) -> list[dict[str, Any]]:
        return [row for _, row in self.store.configs_with_prefix(key + "/history/")]

    def list(self, query: str = "") -> list[dict[str, Any]]:
        term = query.casefold().strip()
        items = []
        for state in [self.current(), *self._all(self.key())]:
            info = describe(state)
            if (
                term
                and term not in info["title"].casefold()
                and not any(term in m["content"].casefold() for m in state["messages"])
            ):
                continue
            items.append(info)
        items.sort(key=lambda i: (i["pinned"], i["updated_at"]), reverse=True)
        return items

    def change(self, command: ConversationAction, default_view: View) -> None:
        key = self.key()
        prefix = key + "/history/"
        active = self.current()
        if command.current != active["thread_id"]:
            raise ConversationError("chat_thread_changed")
        active["last_view"] = active.get("last_view") or default_view
        action = command.action
        change: dict[str, dict[str, Any] | None] = {}

        def replace(next_state: dict[str, Any], *, discard: bool = False) -> None:
            active.get("native_log", {}).pop("read_resume", None)
            if not discard and (
                active["messages"]
                or active.get("title")
                or active.get("pinned")
                or command.keep_empty
            ):
                change[prefix + active["thread_id"]] = active
            change[key] = next_state
            change[prefix + next_state["thread_id"]] = None

        if action in ("clear", "reveal"):
            if action == "clear":
                active.pop("writing_task", None)
                active.get("native_log", {}).pop("read_resume", None)
            active["hidden_through"] = (
                active["messages"][-1]["id"]
                if action == "clear" and active["messages"]
                else None
            )
            change[key] = active
        elif action == "new":
            fresh = _fresh(command.view or default_view)
            # Accept old clients without changing the new thread's E7 catalog.
            if command.native_trial and fresh["frontdesk_engine"] != "e7":
                from local_host.ai import native_available

                if not native_available():
                    raise ConversationError("chat_action_invalid")
                fresh["native_trial"] = True
            replace(fresh)
        elif action == "view":
            if not command.view:
                raise ConversationError("chat_action_invalid")
            if active["last_view"] == command.view:
                return
            candidates = [
                s
                for s in self._all(key)
                if not s.get("archived") and s.get("last_view") == command.view
            ]
            target = max(
                candidates, key=lambda s: describe(s)["updated_at"], default=None
            )
            if target is None:
                target = _fresh(command.view)
            replace(target)
        else:
            if not command.target:
                raise ConversationError("chat_action_invalid")
            current = command.target == active["thread_id"]
            target_key = key if current else prefix + command.target
            target = active if current else self.store.config(target_key)
            if not target:
                raise ConversationError("chat_thread_not_found")
            if action == "open":
                target.update(archived=False, hidden_through=None)
                if current:
                    change[key] = target
                else:
                    replace(target)
            elif action == "delete":
                if current:
                    replace(_fresh(default_view), discard=True)
                else:
                    change[target_key] = None
            else:
                if action == "rename" and command.title:
                    target["title"] = command.title
                elif action == "pin" and command.enabled is not None:
                    target["pinned"] = command.enabled
                elif action == "archive" and command.enabled is not None:
                    target["archived"] = command.enabled
                else:
                    raise ConversationError("chat_action_invalid")
                change[target_key] = target
                if current and target.get("archived"):
                    replace(_fresh(default_view))
        self.store.update_configs(change)
