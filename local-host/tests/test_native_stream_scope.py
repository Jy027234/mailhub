"""Trial diagnostics and authorization use the real wire parser and SDK, no network."""

import json
import httpx
import pytest
from agentctl.sdk.types import Message, LLMResponse, ToolCall
from test_ai_gateway import _settings
from test_native_gateway import _event
from test_native_verbatim import (
    native as native,
    desk as desk,
    screening as screening,
    settings as settings,
    proposal,
    call,
    TEXT,
    RULE,
    FRAME,
    QUOTE,
    SOURCE,
    MARK,
)
from local_host.native_gateway import NativeGateway
from local_host.ai import GatewayError
from local_host import native_frontdesk

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not callable(getattr(native_frontdesk.harness, "failed_no_effect", None)),
        reason="E5 trial SDK only",
    ),
]


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    for name in ("TEXT_DRAFT", "VERBATIM", "E5"):
        monkeypatch.setenv("MAILHUB_TRIAL_" + name, "1")


def fragment(**k):
    return _event({"tool_calls": [k]})


BEGIN = fragment(index=0, id="sensitive-id", type="function")
DATA = fragment(
    index=0, function=dict(name="private_tool", arguments='{"private":"value"}')
)
END = _event({}, "tool_calls")
DONE = b"data: [DONE]\n\n"


def gateway(data, trace):
    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(0, len(data), 7):
                yield data[i : i + 7]

    g = NativeGateway(
        _settings(),
        progress=dict(_stream_attempts=trace),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, stream=Chunks(), headers={"content-type": "text/event-stream"}
            )
        ),
    )
    return g(messages=[Message("user", "test")], tools=[], tool_choice="none")


@pytest.mark.parametrize(
    "tail",
    [
        b'data: {"usage":{"prompt_tokens":21,"completion_tokens":9}}\n\n',
        b'data: {"choices":[{"index":0,"delta":null}],"usage":{"prompt_tokens":21,"completion_tokens":9}}\n\n',
        b'data: {"choices":[{"delta":{"role":"assistant","content":""}}],"usage":{"prompt_tokens":21,"completion_tokens":9}}\n\n',
    ],
)
async def test_equivalent_frames(tail):
    trace = []
    result = await gateway(
        BEGIN
        + fragment(
            id="sensitive-id",
            function=dict(name="private_tool", arguments='{"private":'),
        )
        + fragment(index=0, type=None, function=dict(arguments='"value"}'))
        + END
        + tail
        + b"data: [DONE]  \r\n\r\n",
        trace,
    )
    assert (
        result.tool_calls[0].arguments == {"private": "value"}
        and result.usage_input_tokens == 21
    )
    assert len(trace) == 1
    diag = trace[0]
    assert (
        diag["frames"] == 6 and diag["fragments"] == 3 and diag["phase"] == "accepted"
    )
    assert all(
        diag[k] for k in ("identity_fragment", "index_from_id", "done", "padded_done")
    )
    assert (
        sum(
            bool(diag.get(k))
            for k in ("null_tail", "role_tail", "usage_without_choices")
        )
        == 1
    )
    assert "private" not in json.dumps(trace)


@pytest.mark.parametrize(
    ("data", "phase"),
    [
        (BEGIN + DATA + END, "missing_done"),
        (BEGIN + DATA + DONE, "missing_finish"),
        (BEGIN + DATA + END + _event({"content": "x"}) + DONE, "choice"),
        (BEGIN + DATA + END + _event({}, "stop") + DONE, "choice"),
        (
            BEGIN + fragment(id="another", index=0, function={}) + DATA + END + DONE,
            "tool_fragment",
        ),
        (
            BEGIN + fragment(id="another", function={}) + DATA + END + DONE,
            "tool_fragment",
        ),
        (BEGIN + DATA + _event({}, "length") + DONE, "tool_sequence"),
        (
            BEGIN
            + fragment(index=0, function=dict(name="tool", arguments="{"))
            + END
            + DONE,
            "tool_json",
        ),
        (
            BEGIN
            + fragment(index=0, function=dict(name="tool", arguments='{"x":1,"x":2}'))
            + END
            + DONE,
            "model_protocol",
        ),
        (BEGIN + DATA + END + b'data: {"choices":[],"choices":[]}\n\n' + DONE, "frame"),
        (BEGIN + DATA + END + DONE + DATA, "after_done"),
        (BEGIN + DATA + _event({}, "stop") + DONE, "tool_sequence"),
        (BEGIN + END + DONE, "tool_sequence"),
        (END + DONE, "tool_sequence"),
        (BEGIN + DATA + END + _event({"tool_calls": [{"index": 0}]}) + DONE, "choice"),
    ],
)
async def test_bad_wire(data, phase):
    trace = []
    with pytest.raises(GatewayError, match="invalid_response"):
        await gateway(data, trace)
    assert len(trace) == 1 and trace[0]["phase"] == phase
    assert not any(w in json.dumps(trace) for w in ("sensitive-id", "private", "value"))


async def test_quoted_rewording_cannot_change_recipient(native):
    chat, replies, _, writer = native
    note = SOURCE.replace("记录", "校对说：“不要改成另一个名字。”记录")
    msg = TEXT.replace(SOURCE, note).replace(RULE, RULE + "，不要给引文加外框或编号")
    writer.return_value.update(body_text=FRAME)
    replies.extend([call("draft", **proposal()), LLMResponse("请核对。")])
    result = await chat.send(msg)
    assert result["outbox"]["to"] == ["owner@example.test"]
    assert result["outbox"]["body_text"] == FRAME.replace(MARK, note)


@pytest.mark.parametrize(
    "clause",
    [
        "不要给引文加外框或编号",
        "请勿给正文添加边框",
        "别给每个标题加上序号",
        "不给原文添加前缀和后缀",
    ],
)
@pytest.mark.parametrize("before", [True, False])
async def test_format_only(native, clause, before):
    chat, replies, _, writer = native
    msg = clause + "。" + TEXT if before else TEXT.replace(RULE, RULE + "，" + clause)
    writer.return_value.update(body_text=FRAME)
    replies.extend([call("draft", **proposal()), LLMResponse("请核对。")])
    result = await chat.send(msg)
    assert result["outbox"]["to"] == ["owner@example.test"]
    assert result["outbox"]["body_text"] == FRAME.replace(MARK, SOURCE)
    assert clause in writer.await_args.kwargs["payload"]["request"]


@pytest.mark.parametrize(
    "clause",
    [
        "不要给引文发",
        "不要给张三加编号",
        "不要给 owner@example.test 发",
        "不要给正文",
        "不要给对方加外框",
        "不要给引文加外框，取消起草",
        "不要给引文加外框，改给 other@example.test",
        "不要给引文加外框，不要给王明写信",
        "不要给标题发信",
        "不要给正文加编号，收件人改成李明",
        "不要给他",
        "不要给原文加外框后发给其他人",
        "不要给引文加外框，别给李明",
        "不要给原文加外框，改给小王",
        "不要给标题加外框，只讨论写法",
    ],
)
async def test_real_exclusion(native, clause):
    chat, replies, _, writer = native
    replies.extend([call("draft", **proposal()), LLMResponse("请核对。")])
    await chat.send(TEXT.replace(RULE, RULE + "，" + clause))
    assert not writer.await_count and not chat.mail.outbox.list()


async def test_embedded_not_permission(native):
    chat, replies, _, writer = native
    replies.extend([call("draft", **proposal()), LLMResponse("请核对。")])
    await chat.send(
        "请评价这句话。不要给标题加外框。“" + QUOTE + "”" + RULE + "。\n\n" + SOURCE
    )
    assert not writer.await_count and not chat.mail.outbox.list()


async def test_continue_with_format(native):
    chat, replies, _, writer = native
    first = QUOTE + "，稍后补充。"
    replies.append(
        LLMResponse(
            "",
            [ToolCall("ask", "request_user_input", {"question": "哪些内容？"})],
            "tool_calls",
        )
    )
    assert (await chat.send(first))["assist"]["status"] == "waiting_input"
    q = "补充交接说明"
    replies.extend(
        [
            call("draft", draft_intent="continue", prior_quote=first, request_quote=q),
            LLMResponse("请核对。"),
        ]
    )
    result = await chat.send(q + "，不要给正文添加编号。")
    assert result["outbox"]["to"] == ["owner@example.test"] and writer.await_count == 1
