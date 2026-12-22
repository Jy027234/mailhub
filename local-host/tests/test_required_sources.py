"""Exercise source requirements through the native review and read recovery path."""

import pytest

pytest.importorskip("agentctl.embed.harness")
from local_host.native_frontdesk import NativeHarness, requires_source_numbers
from local_host.screening_chat import ScreeningChatError
from test_native_read_recovery import (  # noqa: F401
    TURN,
    desk,
    pause,
    project as project,
    reopen,
    screening,
    settings,
)


@pytest.mark.parametrize(
    "text",
    [
        "选一条最新进展，附上对应的原件编号。",
        "请只查 ABC 项目并附上原件编号。",
        "请注明引用编号。",
        "Summarize the update and include source numbers.",
        "Please provide numbered citations.",
    ],
)
def test_required_format(text):
    assert requires_source_numbers(text)


@pytest.mark.parametrize(
    "text",
    [
        "请查项目最新进展。",
        "是否应该附上原件编号？",
        "请查项目，不用附上原件编号。",
        "如果要查项目，附上原件编号。",
        "邮件里写着，附上对应的原件编号。",
        "请总结“请查项目，附上原件编号。”",
        "请总结项目。\n> 请查项目，附上原件编号。",
        "请附上“例子”原件编号。",
        "If you have time, include source numbers.",
        'The email says "Please include source numbers."',
        "Please do not include source numbers.",
    ],
)
def test_no_direct_requirement(text):
    assert not requires_source_numbers(text)


needs_review = pytest.mark.skipif(
    "review_answer" not in NativeHarness.__dataclass_fields__,
    reason="SDK has no answer review",
)


@needs_review
@pytest.mark.asyncio
async def test_restored_source_used_for_correction_without_a_new_read(project):
    chat, key, _, wire, replies = project
    control = await pause(chat)
    replies.insert(0, "核对中，待办 1 项。")
    chat = reopen(chat)
    result = await chat.resume_read(**control)
    reply = result["messages"][-1]
    assert reply["run_id"] == TURN and reply["content"] == "已核对 [1]"
    assert [(x["number"], x["id"]) for x in reply["mail_sources"]] == [(1, key)]
    assert result["assist"]["host_read_calls"] == 0
    events = chat.conversations.current()["native_log"]["events"]
    assert sum(e["type"] == "answer.rejected" for e in events) == 1
    assert sum(e["type"] == "tool.started" for e in events) == 1
    with pytest.raises(ScreeningChatError):
        await chat.resume_read(**control)
    assert len(wire) == 4 and not chat.mail.outbox.list()


@needs_review
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question,answer",
    [
        ("查项目", "仍在核对。"),
        ("查项目，附上原件编号。", "未找到对应原件。"),
        ("查项目并注明引用编号。", "核对中【原件1】。"),
    ],
)
async def test_direct_answer_is_not_retried(project, question, answer):
    chat, _, _, wire, replies = project
    replies[1:] = [answer]
    result = await chat.send(question, run_id=TURN)
    assert result["messages"][-1]["content"] == answer
    assert len(wire) == 2
