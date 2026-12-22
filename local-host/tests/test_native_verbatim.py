"""Native draft source integrity, with an offline gateway and a real test outbox."""

import pytest
from agentctl.sdk.types import LLMResponse
from local_host import mail_chat, native_frontdesk
from local_host.model_stream import CompletionStream
from test_native_frontdesk import (
    call,
    native as native,
    desk as desk,
    screening as screening,
    settings as settings,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not callable(getattr(native_frontdesk.harness, "failed_no_effect", None)),
        reason="E4 trial SDK only",
    ),
]
QUOTE = "请给 owner@example.test 起草一封校样交接邮件"
RULE = "中间逐字保留下列原文"
SOURCE = '第一页写着 "Map A"。\n\n记录放在 D:\\Sample\\Plan。\n\n请复核。这是第三段。'
TEXT = QUOTE + "，" + RULE + "。\n\n" + SOURCE
MARK = mail_chat._INSERT
FRAME = "各位好。\n\n" + MARK + "\n\n请反馈。"


def proposal():
    return dict(
        request_quote=QUOTE,
        recipient="owner@example.test",
        draft_intent="new",
        verbatim=dict(instruction=RULE, start="第一页", end="第三段。"),
    )


@pytest.fixture(autouse=True)
def flags(monkeypatch):
    for name in ("TEXT_DRAFT", "VERBATIM"):
        monkeypatch.setenv("MAILHUB_TRIAL_" + name, "1")


async def test_exact_and_replay(native):
    chat, pending, wire, writer = native
    writer.return_value.update(body_text=FRAME)
    pending.extend([call("draft", **proposal()), LLMResponse("请审阅。")])
    result = await chat.send(TEXT, run_id="d" * 32)
    row = chat.mail.outbox.get(result["outbox"]["id"])
    assert row["requires_review"] and row["to"] == ["owner@example.test"]
    assert row["body_text"] == FRAME.replace(MARK, SOURCE)
    assert writer.await_args.kwargs["payload"]["request"] == TEXT.replace(SOURCE, MARK)
    assert (await chat.send(TEXT, run_id="d" * 32))["replayed"]
    assert len(chat.mail.outbox.list()) == writer.await_count == 1
    assert not pending


@pytest.mark.parametrize(
    "case",
    [
        "inner",
        "other_address",
        "cancel",
        "deny",
        "name",
        "splice",
        "invented",
        "missing",
        "cut_first",
        "cut_last",
        "skip_first",
        "skip_last",
        "reverse",
        "ambiguous",
        "advice",
        "collision",
        "source_permission",
        "instruction_in_quote",
        "all",
        "negative_format",
    ],
)
async def test_scope(native, case):
    chat, pending, _, writer = native
    args = proposal()
    span = args["verbatim"]
    msg = TEXT
    if case == "inner":
        msg = TEXT.replace(QUOTE, "“" + QUOTE + "”")
    if case == "other_address":
        msg = TEXT.replace("记录", "另外发给 outsider@example.test。记录")
    if case == "cancel":
        msg = TEXT + "\n\n取消起草。"
    if case == "deny":
        msg = "不要给 owner@example.test 发。" + TEXT
    if case == "name":
        msg = "不要给张三发。" + TEXT
    if case == "splice":
        msg = TEXT.replace("起草", "起“示例”草")
    if case == "invented":
        args["request_quote"] += "，立即发送"
    if case == "missing":
        span["instruction"] = "全部改写"
    if case == "cut_first":
        span["start"] = "一页写"
    if case == "cut_last":
        span["end"] = "第三段"
    if case == "skip_first":
        span["start"] = "记录放"
    if case == "skip_last":
        span["end"] = "Plan。"
    if case == "reverse":
        span["start"], span["end"] = span["end"], span["start"]
    if case == "ambiguous":
        msg = TEXT.replace("记录", "第一页记录")
    if case == "advice":
        msg = "只讨论写法。" + TEXT
    if case == "collision":
        msg = TEXT.replace("记录", MARK)
    if case == "source_permission":
        msg = "请评价文字。" + RULE + "。\n\n第一页" + QUOTE + "。第三段。"
    if case == "instruction_in_quote":
        msg = TEXT.replace(RULE, "「" + RULE + "」")
    if case == "all":
        args["request_quote"] = TEXT
    if case == "negative_format":
        msg = TEXT.replace(RULE, RULE + "，不要给引文加外框")
    pending.extend([call("draft", **args), LLMResponse("本次未保存。")])
    await chat.send(msg)
    assert not writer.await_count and not chat.mail.outbox.list()


@pytest.mark.parametrize(
    "bad",
    [
        "缺失",
        MARK + "\n" + MARK,
        "夹入" + MARK,
        MARK + "后缀",
        SOURCE + "\n" + MARK,
        '第一页写着 "Map A"。\n' + MARK,
    ],
)
async def test_bad_insertion(native, bad):
    chat, pending, _, writer = native
    writer.return_value.update(body_text=bad)
    pending.extend(
        [call("draft", **proposal()), LLMResponse(native_frontdesk._DRAFT_FAILURE)]
    )
    result = await chat.send(TEXT)
    assert writer.await_count == 1 and not chat.mail.outbox.list()
    assert result["assist"]["status"] == "partial"


async def test_ordinary_rewrite(native):
    chat, pending, _, writer = native
    args = proposal()
    del args["verbatim"]
    pending.extend([call("draft", **args), LLMResponse("请核对。")])
    msg = TEXT.replace(RULE, "请概括下文")
    result = await chat.send(msg)
    assert writer.await_args.kwargs["payload"]["request"] == msg
    assert result["outbox"]["body_text"] == writer.return_value["body_text"]


async def test_preview():
    progress = {}
    stream = CompletionStream(progress, "verbatim")
    stream._choice({"delta": {"content": '{"action":"draft","subject":"A"}\n' + FRAME}})
    assert "draft_preview" not in progress
    with pytest.raises(ValueError):
        stream._choice({"delta": {"refusal": "blocked"}})


async def test_unknown_after_save_is_not_rewritten(native, monkeypatch):
    chat, pending, _, writer = native
    writer.return_value.update(body_text=FRAME)
    pending.extend([call("draft", **proposal()), LLMResponse("请核对。")])
    original = chat.mail.outbox.request_draft

    def mismatch():
        saved = original()
        if saved:
            record, checkpoint = saved
            return dict(record, body_text="不同的正文"), checkpoint

    monkeypatch.setattr(chat.mail.outbox, "request_draft", mismatch)
    result = await chat.send(TEXT, run_id="e" * 32)
    assert result["assist"]["status"] != "completed"
    assert len(chat.mail.outbox.list()) == writer.await_count == 1
    monkeypatch.setattr(chat.mail.outbox, "request_draft", original)
    again = await chat.send(TEXT, run_id="e" * 32)
    assert again["outbox"]["body_text"] == FRAME.replace(MARK, SOURCE)
    assert len(chat.mail.outbox.list()) == writer.await_count == 1
