"""Turn-local OpenAI SSE decoding. Only a complete response can reach Agentctl."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Literal

from pydantic_core import from_json


live_response: ContextVar[tuple[dict, bool | Literal["text", "verbatim"]] | None] = (
    ContextVar("mailhub_live_response", default=None)
)


def text_writer() -> bool:
    live = live_response.get()
    return live is not None and live[1] in ("text", "verbatim")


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


class StreamInterrupted(ConnectionError):
    """The transport ended between complete events, without a terminal marker."""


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
        attempts = progress.get("_stream_attempts")
        self.audit = None
        self.strict = attempts is not None and progress.get("_strict_stream", False)
        if attempts is not None:
            self.audit = dict(
                frames=0, fragments=0, done=False, finish="missing", phase="sse"
            )
            attempts.append(self.audit)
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
                if self.audit is not None:
                    self.audit["phase"] = "after_done"
                raise ValueError
            if self.audit is not None:
                self.audit["phase"] = "frame"
                self.audit["frames"] += 1
                if data != b"[DONE]" and data.strip() == b"[DONE]":
                    self.audit["padded_done"] = True
                data = data.strip()
                if not data:
                    self.audit["blank_event"] = True
                    return
            if data == b"[DONE]":
                self.done = True
                if self.audit is not None:
                    self.audit.update(done=True, phase="terminal")
                return
            if self.audit is None:
                event = json.loads(data)
            else:
                from local_host.ai import _distinct_values

                event = json.loads(data, object_pairs_hook=_distinct_values)
                self.audit["phase"] = "envelope"
            if not isinstance(event, dict) or event.get("error"):
                raise ValueError
            if self.strict and any(
                k in event for k in ("delta", "message", "tool_calls", "function_call")
            ):
                raise ValueError
            if event.get("usage") is not None:
                self.usage = event["usage"]
            choices = event.get("choices")
            if (
                self.audit is not None
                and self.finish
                and choices is None
                and isinstance(event.get("usage"), dict)
            ):
                self.audit["usage_without_choices"] = True
                choices = []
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
                if self.audit is not None:
                    self.audit["phase"] = "choice"
                self._choice(choices[0])
                if self.audit is not None and self.finish:
                    self.audit.update(
                        phase="terminal",
                        finish=self.finish
                        if self.finish
                        in ("stop", "length", "tool_calls", "content_filter")
                        else "other",
                    )

    def _choice(self, choice):
        if choice.get("index", 0) != 0:
            raise ValueError
        delta = choice.get("delta")
        if delta is None and (
            choice.get("finish_reason") or (self.audit is not None and self.finish)
        ):
            if self.audit is not None and not choice.get("finish_reason"):
                self.audit["null_tail"] = True
            delta = {}
        if not isinstance(delta, dict) or delta.get("role") not in (None, "assistant"):
            raise ValueError
        if self.strict:
            if choice.get("finish_reason") not in (
                None,
                "stop",
                "tool_calls",
                "length",
                "content_filter",
            ):
                raise ValueError
            if delta.get("tool_calls") is not None and not isinstance(
                delta["tool_calls"], list
            ):
                raise ValueError
        if self.audit is not None and (
            choice.get("message") or delta.get("function_call") or delta.get("refusal")
        ):
            raise ValueError
        if self.writer in ("text", "verbatim") and any(
            delta.get(k) for k in ("refusal", "tool_calls", "function_call")
        ):
            raise ValueError
        if self.finish:
            # Some compatible gateways attach an empty choice to usage.
            if self.audit is not None and delta.get("role") == "assistant":
                self.audit["role_tail"] = True
                delta = {k: v for k, v in delta.items() if k != "role"}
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
            if self.audit is not None:
                self.audit["phase"] = "tool_fragment"
                self.audit["fragments"] += 1
            index = call.get("index")
            if self.audit is not None and index is None and call.get("id"):
                # A continuation may omit the index only if its stable ID is already bound.
                matches = [
                    k for k, v in self.calls.items() if v.get("id") == call["id"]
                ]
                if len(matches) == 1:
                    index = matches[0]
                    self.audit["index_from_id"] = True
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
            function = call.get("function")
            if self.audit is not None:
                if function is None and call.get("id"):
                    self.audit["identity_fragment"] = True
                    function = {}
                if not isinstance(function, dict) or any(
                    function.get(k) is not None and not isinstance(function[k], str)
                    for k in ("name", "arguments")
                ):
                    raise ValueError
            for field in ("name", "arguments"):
                item["function"][field] += function.get(field) or ""
        if delta.get("content"):
            self._display()
            if watch := self.progress.get("live"):
                watch.notify()
        self.finish = choice.get("finish_reason")

    def _display(self):
        text = self.message["content"]
        if self.writer == "verbatim":
            # The raw stream contains a private placeholder until host assembly.
            return
        if not self.writer:
            # A pending answer can still fail source or action verification.
            self.progress["generated"] = len(text)
            return
        now = monotonic()
        if now < self.preview_at:
            return
        self.preview_at = now + 0.12
        if self.writer == "text":
            from local_host.ai import _text_draft

            draft = _text_draft(text)
            if draft and draft["action"] == "draft":
                self.progress["draft_preview"] = draft["body_text"]
            return
        try:
            draft = from_json(text, allow_partial="trailing-strings")
        except (ValueError, TypeError):
            return
        if isinstance(draft, dict) and draft.get("action") == "draft":
            body = draft.get("body_text")
            if isinstance(body, str) and body:
                self.progress["draft_preview"] = body

    def result(self):
        if self.strict:
            # Do not invent a frame boundary for trailing bytes, even a partial [DONE].
            if self.lines or self.buffer.strip():
                self.audit["phase"] = "incomplete_frame"
                raise ValueError
            if not self.done:
                self.audit["phase"] = "missing_done"
                if self.finish in ("length", "content_filter") or (
                    self.finish == "tool_calls" and not self.calls
                ):
                    self.audit["phase"] = "invalid_finish"
                    raise ValueError
                if self.finish and self.calls:
                    # SDK normally validates arguments. At EOF do not classify a
                    # demonstrably broken completed proposal as a clean transport loss.
                    from local_host.ai import _strict_object

                    if (
                        self.finish != "tool_calls"
                        or sorted(self.calls) != list(range(len(self.calls)))
                        or len({v.get("id") for v in self.calls.values()})
                        != len(self.calls)
                        or any(
                            not item.get("id")
                            or not item["function"]["name"]
                            or _strict_object(item["function"]["arguments"]) is None
                            for item in self.calls.values()
                        )
                    ):
                        self.audit["phase"] = "invalid_tool_at_eof"
                        raise ValueError
                raise StreamInterrupted
        else:
            self.feed(b"\n\n")
        if self.audit is not None:
            self.audit["phase"] = "missing_done" if not self.done else "missing_finish"
        if not self.done or not self.finish:
            raise ValueError
        if self.audit is not None and self.finish == "tool_calls" and not self.calls:
            self.audit["phase"] = "tool_sequence"
            raise ValueError
        if self.calls:
            if self.audit is not None:
                self.audit["phase"] = "tool_sequence"
                if self.finish == "length" or any(
                    not v.get("id") or not v["function"]["name"]
                    for v in self.calls.values()
                ):
                    raise ValueError
            if sorted(self.calls) != list(
                range(len(self.calls))
            ) or self.finish not in ("tool_calls", "length"):
                raise ValueError
            self.message["tool_calls"] = [self.calls[i] for i in range(len(self.calls))]
        if self.audit is not None:
            self.audit["phase"] = "envelope_valid"
        return {
            "choices": [{"message": self.message, "finish_reason": self.finish}],
            "usage": self.usage,
        }
