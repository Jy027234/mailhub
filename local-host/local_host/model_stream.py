"""Turn-local OpenAI SSE decoding. Only a complete response can reach Agentctl."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from pydantic_core import from_json


live_response: ContextVar[tuple[dict, bool] | None] = ContextVar(
    "mailhub_live_response", default=None
)


class LiveProgress:
    """Wake only this request's listeners. Never enqueue private text or model events."""

    def __init__(self, check):
        self.check = check
        self.revision = 0
        self.changed = asyncio.Event()

    def notify(self):
        self.revision += 1
        self.changed.set()

    async def wait(self, after):
        if after == self.revision:
            self.changed.clear()
            try:
                async with asyncio.timeout(2):
                    await self.changed.wait()
            except TimeoutError:
                pass


@contextmanager
def live_updates(progress, *, writer=False):
    token = live_response.set((progress, writer) if progress is not None else None)
    try:
        yield
    finally:
        live_response.reset(token)
        if progress is not None:
            progress.pop("generated", None)
            progress.pop("draft_preview", None)
            if watch := progress.get("live"):
                watch.notify()


class CompletionStream:
    def __init__(self, progress, writer):
        self.progress = progress
        self.writer = writer
        self.buffer = bytearray()
        self.lines = []
        self.message = {"role": "assistant", "content": ""}
        self.calls = {}
        self.usage = None
        self.receiving = False
        self.finish = None
        self.done = False
        self.preview_at = 0.0
        progress.pop("draft_preview", None)
        progress.pop("generated", None)

    def feed(self, chunk):
        self.buffer.extend(chunk)
        lines = self.buffer.split(b"\n")
        self.buffer = lines.pop()
        for line in lines:
            self._line(line.rstrip(b"\r"))

    def _line(self, line):
        if line.startswith(b"data:"):
            self.lines.append(line[5:].lstrip())
        elif not line and self.lines:
            data = b"\n".join(self.lines)
            self.lines.clear()
            if self.done:
                raise ValueError
            if data == b"[DONE]":
                self.done = True
                return
            event = json.loads(data)
            if not isinstance(event, dict) or event.get("error"):
                raise ValueError
            if event.get("usage") is not None:
                self.usage = event["usage"]
            choices = event.get("choices")
            if not isinstance(choices, list) or len(choices) > 1:
                raise ValueError
            if choices:
                if not self.receiving:
                    self.receiving = True
                    if (watch := self.progress.get("live")) and not self.progress.get(
                        "committing"
                    ):
                        self.progress["stage"] = (
                            "正在撰写邮件"
                            if self.writer
                            else (
                                "正在整理已查资料"
                                if self.progress.get("activity")
                                else "正在处理你的要求"
                            )
                        )
                        watch.notify()
                self._choice(choices[0])

    def _choice(self, choice):
        if choice.get("index", 0) != 0:
            raise ValueError
        delta = choice.get("delta")
        if delta is None and choice.get("finish_reason"):
            delta = {}
        if not isinstance(delta, dict) or delta.get("role") not in (None, "assistant"):
            raise ValueError
        if self.finish:
            # Some compatible gateways attach an empty choice to usage.
            if any(delta.values()) or choice.get("finish_reason") not in (
                None,
                self.finish,
            ):
                raise ValueError
            return
        for field in ("content", "reasoning_content"):
            fragment = delta.get(field)
            if fragment is not None:
                self.message[field] = self.message.get(field, "") + fragment
        for call in delta.get("tool_calls") or []:
            index = call["index"]
            if (
                type(index) is not int
                or index < 0
                or call.get("type") not in (None, "", "function")
            ):
                raise ValueError
            item = self.calls.setdefault(
                index, dict(type="function", function={"name": "", "arguments": ""})
            )
            if call.get("id"):
                if (
                    not isinstance(call["id"], str)
                    or item.setdefault("id", call["id"]) != call["id"]
                ):
                    raise ValueError
            for field in ("name", "arguments"):
                item["function"][field] += call["function"].get(field) or ""
        if delta.get("content"):
            self._display()
            if watch := self.progress.get("live"):
                watch.notify()
        self.finish = choice.get("finish_reason")

    def _display(self):
        text = self.message["content"]
        if not self.writer:
            # A pending answer can still fail source or action verification.
            self.progress["generated"] = len(text)
            return
        now = monotonic()
        if now < self.preview_at:
            return
        self.preview_at = now + 0.12
        try:
            draft = from_json(text, allow_partial="trailing-strings")
        except (ValueError, TypeError):
            return
        if isinstance(draft, dict) and draft.get("action") == "draft":
            body = draft.get("body_text")
            if isinstance(body, str) and body:
                self.progress["draft_preview"] = body

    def result(self):
        self.feed(b"\n\n")
        if not self.done or not self.finish:
            raise ValueError
        if self.calls:
            if sorted(self.calls) != list(
                range(len(self.calls))
            ) or self.finish not in ("tool_calls", "length"):
                raise ValueError
            self.message["tool_calls"] = [self.calls[i] for i in range(len(self.calls))]
        return {
            "choices": [{"message": self.message, "finish_reason": self.finish}],
            "usage": self.usage,
        }
