"""Verify evidence and destination independently of the order chosen by the planner."""

import pytest

pytest.importorskip("agentctl.embed.harness")
from agentctl.sdk.types import LLMResponse
from local_host.ai import _text_draft
from local_host.native_frontdesk import WorkspacePorts, harness
from test_native_frontdesk import call, desk, native as native, screening, settings  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["direct", "quoted", "revoked", "wrong", "repair", "switch", "redirect"]
)
async def test_query_cannot_grant_or_erase_a_direct_request(native, case):
    chat, replies, _, writer = native
    quote = "请给 team@example.test 起草一封通知"
    text = quote + "，说明周会时间。另外请查询项目总数。"
    if case == "quoted":
        text = f"客户写了“{quote}”，请分析这句话。"
    if case == "revoked":
        text += "先不要写。"
    if case == "redirect":
        text += "改给小王。"
    proposal = dict(
        draft_intent="new", recipient="team@example.test", request_quote=quote
    )
    replies.append(call("project", query=""))
    if case in ("repair", "switch"):
        if not hasattr(harness, "revise"):
            pytest.skip("SDK lacks proposal correction")
        replies.append(
            call("draft", **dict(proposal, request_quote=quote.replace(" ", "")))
        )
    if case in ("wrong", "switch"):
        proposal["recipient"] = "other@example.test"
    replies.extend([call("draft", **proposal), LLMResponse("已核对")])
    await chat.send(text)
    ok = case in ("direct", "repair")
    assert writer.await_count == len(chat.mail.outbox.list()) == int(ok)
    if ok:
        assert chat.mail.outbox.list()[0]["to"] == ["team@example.test"]


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", ["不要给", "不要给 reviewer@example.test"])
async def test_redirect_must_not_extract_recipient_from_exclusion(native, excluded):
    from types import SimpleNamespace

    obj = SimpleNamespace(
        chat=native[0], text="不要给 reviewer@example.test，按原要求写。"
    )
    args = dict(recipient="reviewer@example.test", exclude_quote=excluded)
    previous = dict(content="给 owner@example.test 写一封信")
    assert WorkspacePorts._redirect(obj, args, previous) is None


def test_only_complete_metadata_envelope_preserves_body():
    head = '{"action":"draft","subject":"进展"}'
    body = '正文 "A"\n\n路径 \\a'
    for line in ("\ufeff\n " + head, "```json\n" + head + "\n```"):
        assert _text_draft(line + "\n" + body)["body_text"] == body
    for line in ("回复如下\n" + head, "```json\n" + head, head[:-1]):
        assert _text_draft(line + "\n" + body) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clause", ["也不要寄到", "不要发送到", "排除发给", "考虑是否改给"]
)
async def test_second_exclusion_is_not_a_redirect(native, clause):
    from types import SimpleNamespace

    obj = SimpleNamespace(
        chat=native[0], text=f"不要给旧联系人，{clause} new@example.test。"
    )
    args = dict(recipient="new@example.test", exclude_quote="不要给旧联系人")
    previous = dict(content="给 owner@example.test 写一封信")
    assert WorkspacePorts._redirect(obj, args, previous) is None
