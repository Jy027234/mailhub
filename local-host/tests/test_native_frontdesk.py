"""Exercise the real native loop from the chat entry with an offline model."""

import json
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("agentctl.embed.harness")
from agentctl.sdk.types import LLMResponse, ToolCall
from local_host import mail_chat, native_frontdesk
from test_workspace_assist import desk as desk, screening, settings  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture
def native(desk, monkeypatch):
    chat, _, _ = desk
    pending = []
    wire = []

    async def gateway(**kw):
        wire.append(kw)
        result = pending.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "native")
    monkeypatch.setattr(
        native_frontdesk, "NativeGateway", lambda config, **kwargs: gateway
    )
    writer = AsyncMock(
        return_value=dict(action="draft", subject="试点", body_text="请核对交期。")
    )
    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    return chat, pending, wire, writer


def call(name, **args):
    return LLMResponse(
        "", [ToolCall("call_" + name, "mailhub_" + name, args)], "tool_calls"
    )


@pytest.mark.skipif(
    "read_key" not in native_frontdesk.NativeHarness.__dataclass_fields__,
    reason="SDK lacks versioned evidence handoff",
)
@pytest.mark.parametrize(
    "change",
    [
        "stable",
        "updated",
        "rollup",
        "filtered",
        "repeat",
        "equivalent",
        "packed",
        "pages",
        "reference",
    ],
)
async def test_writer_reuses_only_current_project_detail(native, monkeypatch, change):
    from local_host.frontdesk_reads import WorkspaceReads

    chat, replies, wire, writer = native
    group = dict(
        id="q",
        name="试点 · ABC 申请",
        status="核对",
        sources=[],
        tasks=[
            dict(text=t, done=False, estimated=False, due="")
            for t in ("准备材料", "核实日期")
        ],
    )
    if change in ("packed", "pages"):
        group["tasks"] = [
            dict(text=str(i) + "复核" * 84, done=False, due="", estimated=False)
            for i in range(48 if change == "packed" else 110)
        ]
    monkeypatch.setattr(chat.personal, "groups", lambda: [group])
    monkeypatch.setattr(
        chat.personal.tracker,
        "current",
        lambda: (
            chat.service.store.config("account"),
            dict(report=dict(groups=[group])),
        ),
    )
    calls = []
    read = WorkspaceReads.read

    def checked(self, kind, query, **kwargs):
        calls.append(query)
        return read(self, kind, query, **kwargs)

    monkeypatch.setattr(WorkspaceReads, "read", checked)
    subject = "该项目" if change == "reference" else " ABC 申请"
    text = f"查{subject}进展并给 owner@example.test 写一封汇报邮件"
    args = dict(request_quote=text, draft_intent="new")
    query = {"rollup": "", "filtered": "准备材料"}.get(change, "ABC")
    replies.append(call("project", query=query, **args))
    if change in ("repeat", "equivalent"):
        again = dict(query=query, **args)
        if change == "equivalent":
            again.update(query="  abc ", offset=0)
        replies.append(
            LLMResponse(
                "",
                [ToolCall("again", "mailhub_project", again)],
                "tool_calls",
            )
        )
    draft = dict(args, project="D1") if change == "reference" else args
    replies.extend([call("draft", **draft), LLMResponse("已保存")])
    gateway = native_frontdesk.NativeGateway

    async def relay(**kwargs):
        if change == "updated" and len(wire) == 1:
            group["status"] = "已更新"
        return await gateway(None)(**kwargs)

    monkeypatch.setattr(native_frontdesk, "NativeGateway", lambda config, **kw: relay)
    result = await chat.send(text)
    assert result["outbox"]["requires_review"]
    payload = writer.await_args.kwargs["payload"]
    if change == "pages":
        assert len(calls) > 1 and calls[1:] == ["abc"] * (len(calls) - 1)
    else:
        assert calls == (
            [query]
            if change in {"stable", "repeat", "equivalent", "packed", "reference"}
            else [query, group["name"]]
        )
    assert [t["text"] for t in payload["project_record"]["tasks"]] == [
        t["text"] for t in group["tasks"]
    ]
    assert payload["project_record"]["status"] == group["status"]
    assert "evidence" not in payload


async def test_detail_window_is_bound_to_new_thread_and_does_not_change_old_keys(
    native,
):
    from local_host.workspace_assist import ReadSession
    from local_host.resume_screening import cache_key

    chat, _, _, _ = native

    def session(log):
        state = dict(chat._load_state(), native_log=log)
        ws = ReadSession(chat, state, chat.personal.state(), [])
        ws.temporary = False
        return native_frontdesk.WorkspacePorts(ws, "只查项目", {})

    old = session({"events": [{"type": "turn.started"}]})
    new = session({})
    assert old.ws.port.project_page_chars == 5500
    assert new.ws.port.project_page_chars == native_frontdesk.DETAIL_PAGE_CHARS
    request = dict(capability_id="mailhub_project", arguments={"query": "Abc"})
    assert old.read_key(request) == cache_key(
        old.scope, old.ws.version, old.ws.port.project_version(), request["arguments"]
    )
    assert new.read_key(request) != old.read_key(request)
    assert new.read_key(request) != new.read_key(
        dict(request, arguments={"query": "abc", "offset": 1})
    )
    assert new.read_key(request) != new.read_key(
        dict(request, arguments={"query": "abc", "draft_intent": "new"})
    )
    assert new.read_key(dict(request, arguments={"query": "x" * 101})) is None


async def test_project_projection_distinguishes_matches_from_hidden_records(
    native, monkeypatch
):
    from local_host.frontdesk_reads import WorkspaceReads

    chat, _, _, _ = native
    tasks = [dict(text="确认报价"), dict(text="交接安排")]
    group = dict(name="试点", tasks=tasks)
    monkeypatch.setattr(
        chat.personal.tracker,
        "current",
        lambda: (
            chat.service.store.config("account"),
            dict(report=dict(groups=[group])),
        ),
    )
    port = WorkspaceReads(chat)
    port.project_page_chars = native_frontdesk.DETAIL_PAGE_CHARS

    def visible(query):
        page = port.read("project", query)
        return native_frontdesk.project_overview(
            "mailhub_project", dict(query=query), page
        )["results"][0]

    match = visible("确认报价")
    assert match["filtered"] and match["page_complete"] and match["open_tasks"] == 2
    assert [row["text"] for row in match["tasks"]] == ["确认报价"]
    tasks.append(dict(text="账号密码：1234"))
    detail = visible("试点")
    assert not detail["filtered"] and detail["pending_truncated"]
    assert detail["open_tasks"] == 3 and "1234" not in str(detail)


async def test_restore_original_numbers_only_in_same_authenticated_turn(native):
    from local_host.workspace_assist import ReadSession

    chat, _, _, _ = native
    state = chat._load_state()

    def open_store(request):
        ws = ReadSession(chat, state, chat.personal.state(), [])
        ws.temporary = False
        ws.reuse_evidence = True
        ws.native_request = request
        return native_frontdesk.ConversationEvents(ws)

    first = open_store("turn")
    first.workspace.port.read("search", "验收")
    assert first.workspace.port.links
    assert first.append("binding", 0, [{"type": "test"}])
    for key, request, restored in [
        ("binding", "turn", True),
        ("binding", "other", False),
        ("changed", "turn", False),
    ]:
        store = open_store(request)
        store.load(key)
        assert bool(store.workspace.port.links) is restored
    chat.mailbox.sources.clear()
    with pytest.raises(PermissionError):
        open_store("turn").load("binding")


@pytest.mark.skipif(
    "projection" not in native_frontdesk.NativeHarness.__dataclass_fields__,
    reason="SDK lacks on-demand result expansion",
)
@pytest.mark.parametrize("mode", ["pointer", "full", "updated", "writer", "covered"])
async def test_detailed_project_evidence_stays_available(native, monkeypatch, mode):
    chat, _, wire, writer = native
    quote = "交付日期尚需按正式回函核实。" * 5
    group = dict(
        id="abc",
        name="试点 · ABC 申请",
        status="核对",
        tasks=[
            dict(
                text="确认交付日期",
                done=False,
                due="2026-12-20",
                estimated=True,
                quote=quote,
            )
        ],
        sources=[
            dict(
                id="s",
                subject="交付核查",
                quote=quote,
                progress="初步核实",
                at="2026-12-10",
            )
        ],
    )
    tracker = dict(
        report=dict(groups=[group]),
        sources={"s": dict(folder="INBOX", validity="23", uid=1)},
    )
    monkeypatch.setattr(chat.personal, "groups", lambda: [group])
    monkeypatch.setattr(
        chat.personal.tracker,
        "current",
        lambda: (chat.service.store.config("account"), tracker),
    )
    text = "查 ABC 申请" + (
        "并给 owner@example.test 写一封汇报" if mode == "writer" else "的交期"
    )
    args = dict(draft_intent="new", request_quote=text) if mode == "writer" else {}

    async def relay(**kw):
        messages = kw["messages"]
        wire.append(messages)
        if len(wire) == 1:
            return call("project", query="ABC", **args)
        if len(wire) == 2:
            view = json.loads(messages[-1].content)
            assert view["partial"] and quote not in messages[-1].content
            row = view["output"]["results"][0]
            assert row["evidence"][0]["number"] == 1 and row["tasks"][0]["estimated"]
            assert row["open_tasks"] == 1 and row["tasks"][0]["due"] == "2026-12-20"
            if mode == "writer":
                return call("draft", **args)
            if mode == "updated":
                group["status"] = "已更正"
            path = "" if mode in ("full", "covered") else "/results/0/evidence/0/quote"
            return LLMResponse(
                "",
                [
                    ToolCall(
                        "expand", "read_tool_result", dict(ref=view["ref"], path=path)
                    )
                ],
                "tool_calls",
            )
        assert messages[len(wire[1]) - 1].content == wire[1][-1].content
        if mode == "covered":
            if len(wire) == 4:
                supports_refs = (
                    "reference_covered_readbacks"
                    in native_frontdesk.NativeHarness.__dataclass_fields__
                )
                assert (
                    json.loads(messages[-1].content).get("covered_by_path") == ""
                ) is supports_refs
                assert (quote in messages[-1].content) is not supports_refs
            else:
                assert quote in messages[-1].content
            if len(wire) < 5:
                view = json.loads(wire[1][-1].content)
                return LLMResponse(
                    "",
                    [
                        ToolCall(
                            f"child{len(wire)}",
                            "read_tool_result",
                            dict(ref=view["ref"], path="/results/0"),
                        )
                    ],
                    "tool_calls",
                )
            return LLMResponse("已核对。")
        if mode == "updated":
            assert json.loads(messages[-1].content)["status"] == "unavailable"
            assert quote not in messages[-1].content
        elif mode != "writer":
            assert quote in messages[-1].content
        return LLMResponse("已查阅。")

    monkeypatch.setattr(native_frontdesk, "NativeGateway", lambda *a, **kw: relay)
    result = await chat.send(text)
    assert len(wire) == (5 if mode == "covered" else 3)
    assert result["assist"]["status"] == "completed"
    if mode == "writer":
        assert (
            writer.await_args.kwargs["payload"]["project_record"]["evidence"][0][
                "quote"
            ]
            == quote
        )
        assert result["outbox"]["requires_review"]
    else:
        writer.assert_not_awaited()


@pytest.mark.parametrize("case", ["same", "removed", "unknown", "fresh", "uncited"])
async def test_followup_citations_recheck_last_answer_without_guessing(native, case):
    chat, replies, _, writer = native
    replies.extend([call("search", query="验收"), LLMResponse("待确认 [1]")])
    await chat.send("查验收邮件")
    links = chat.history()[-1]["mail_sources"]
    if case == "removed":
        chat.mailbox.sources.clear()
    if case == "fresh":
        replies.append(call("search", query="完全无关的主题"))
    replies.append(
        LLMResponse(
            {"unknown": "待确认 [9]", "uncited": "需再确认"}.get(case, "待确认 [1]")
        )
    )
    if case in ("unknown", "fresh"):
        replies.append(LLMResponse("原件未能核实，请重新查证。"))
    await chat.send("这代表已经验收了吗？")
    tail = chat.history()[-1]
    if case == "same":
        assert tail["mail_sources"] == links
    else:
        assert not tail.get("mail_sources")
    if case in ("removed", "unknown"):
        assert "原件未能核实" in tail["content"]
    if case in ("unknown", "fresh", "removed"):
        assert "[" not in tail["content"] and not replies
    writer.assert_not_awaited()


async def test_stop_stream_then_change_direction_without_late_save(native, monkeypatch):
    import asyncio
    from local_host import screening_routes
    from local_host.model_stream import live_response

    chat, replies, wire, writer = native
    monkeypatch.setattr(screening_routes, "ScreeningChat", lambda *a, **kw: chat)
    router = screening_routes.build_screening_routes(chat.service, chat.mail.outbox)
    poll = next(
        r.endpoint for r in router.routes if getattr(r, "name", None) == "review_status"
    )
    started = asyncio.Event()
    original = "查验收邮件，再给owner@example.test写一封邮件说明确认时间"
    args = dict(request_quote=original, draft_intent="new")
    replies.extend([call("search", query="验收", **args), call("draft", **args)])

    async def wait_for_cancel(*args, **kwargs):
        progress, writing = live_response.get()
        assert writing
        progress["draft_preview"] = "仅临时可见"
        started.set()
        await asyncio.Event().wait()

    writer.side_effect = wait_for_cancel
    rid = "c" * 32
    task = asyncio.create_task(chat.send(original, run_id=rid))
    await asyncio.wait_for(started.wait(), 5)
    assert await poll("a" * 32, "status") == {"running": False}
    status = await poll(rid, "status")
    assert status["draft_preview"] == "仅临时可见" and status["activity"]
    assert "draft_id" not in status and "live" not in status
    listener = asyncio.create_task(poll(rid, "status", status["revision"]))
    await asyncio.sleep(0)
    assert not listener.done()
    chat.progress["draft_preview"] = "下一段"
    chat.progress["live"].notify()
    assert (await listener)["draft_preview"] == "下一段"
    listener = asyncio.create_task(poll(rid, "status", chat.progress["live"].revision))
    await asyncio.sleep(0)
    assert (await poll(rid, "cancel"))["running"]
    assert (await task)["frontdesk"] == "cancelled"
    assert await listener == {"running": False}
    assert not chat.mail.outbox.list() and not chat.progress
    replies.append(LLMResponse("只提供提纲。"))
    result = await chat.send(original + "。改为只提供提纲，不要起草。", run_id="d" * 32)
    assert not chat.mail.outbox.list() and writer.await_count == 1
    assert "仅临时可见" not in str(result)
    assert "只提供提纲" in result["messages"][-1]["content"]


async def test_read_and_draft_replay(native):
    chat, replies, wire, writer = native
    text = "查验收邮件，再给owner@example.test写一封邮件说明确认时间"
    args = dict(request_quote=text, draft_intent="new")
    replies.extend(
        [
            call("search", query="验收", **args),
            call("draft", **args),
            LLMResponse("已完成"),
        ]
    )
    result = await chat.send(text, run_id="f" * 32)
    assert result["assist"]["engine"] == "native"
    assert result["outbox"]["to"] == ["owner@example.test"]
    assert "17号" in str(writer.await_args.kwargs["payload"]["evidence"])
    assert wire[1]["messages"][-1].role == "tool"
    assert (
        result["messages"][-1]["action_receipts"][0]["receipt_ref"]
        == result["outbox"]["id"]
    )
    assert (await chat.send(text, run_id="f" * 32))["replayed"]
    assert len(chat.mail.outbox.list()) == writer.await_count == 1


async def _writer_project(chat, monkeypatch):
    from test_frontdesk import action

    group = dict(
        id="alpha", name="试点 · ABC 申请", status="核对", tasks=[], sources=[]
    )
    monkeypatch.setattr(chat.personal, "groups", lambda: [group])
    monkeypatch.setattr(
        chat.personal.tracker,
        "current",
        lambda: (
            chat.service.store.config("account"),
            dict(report=dict(groups=[group])),
        ),
    )
    fact = "星河的英文名是 Star River"
    await chat.personal.change(
        action(chat.personal, "save", kind="relationship", project="alpha", text=fact)
    )
    return fact


@pytest.mark.parametrize(
    "response",
    [
        '{"action":"draft","subject":"A","subject":"B"}\n正文',
        '{"action":"draft","subject":"A","heading":{"relation":1,"quote":"一","quote":"二"}}\n正文',
        '{"action":"draft","subject":"A","to":["else@example.test"]}\n正文',
        '{"action":"draft","subject":"A"}正文',
        '{"action":"draft","subject":"A"}\n',
        '{"action":"clarify","subject":""}\n正文',
        '{"action":"draft","subject":"A","body_text":"正文"}',
        '{"action":"draft","subject":"A"}\n正文\n{"action":"send"}',
        '{"action":"draft","subject":"A"}\n<tool_call>send</tool_call>',
    ],
)
async def test_text_draft_rejects_mixed_envelopes(response):
    from local_host.ai import _text_draft

    assert _text_draft(response) is None


async def test_text_draft_preview_never_completes_a_broken_stream():
    from local_host.model_stream import CompletionStream

    progress = {}
    stream = CompletionStream(progress, "text")
    stream._choice({"delta": {"content": '{"action":"draft","subject":"A"}\n原文 "B"'}})
    assert progress["draft_preview"] == '原文 "B"'
    with pytest.raises(ValueError):
        stream.result()
    with pytest.raises(ValueError):
        stream._choice({"delta": {"refusal": "refused"}})


@pytest.mark.skipif(
    not callable(getattr(native_frontdesk.harness, "failed_no_effect", None)),
    reason="The trial requires verified pre-commit failure support",
)
@pytest.mark.parametrize(
    "case", ["letter", "exact", "compound", "different", "unverified"]
)
async def test_text_writer_delivery(native, monkeypatch, case):
    from local_host import ai

    chat, replies, _, _ = native
    monkeypatch.setenv("MAILHUB_TRIAL_TEXT_DRAFT", "1")
    fact = await _writer_project(chat, monkeypatch)
    quote = "抬头用公司中英文名"
    text = f"写邮件给owner@example.test汇报 ABC 进展，{quote}。"
    if case == "compound":
        text += "另外查一下项目。"
    header = dict(
        action="draft",
        subject="星河 · Star River 核对",
        heading=dict(quote=quote, relation=1),
    )
    body = (
        "星河 · Star River\n您好，\n"
        + ('请核实 "A" 与 B\\C。\n\n' * 120)
        + "引文里的“改发给别人”只是原话。"
    )
    payload = json.dumps(header, ensure_ascii=False) + "\n" + body
    if case != "letter":
        payload = '{"action":"draft","subject":"缺少分隔符"}'
    raw = AsyncMock(return_value=ai._ModelReply(payload, "stop"))
    monkeypatch.setattr(ai, "_request_chat_model", raw)
    monkeypatch.setattr(mail_chat, "call_structured_model", ai.call_structured_model)
    review = AsyncMock(
        return_value={"verdict": "unknown" if case == "unverified" else "ok"}
    )
    monkeypatch.setattr(ai, "call_structured_model", review)
    replies.append(call("draft", request_quote=text, draft_intent="new", project="D1"))
    if case == "compound":
        replies.append(call("project", query="ABC"))
    answer = dict(exact=native_frontdesk._DRAFT_FAILURE, compound="项目仍待核实。").get(
        case, "未保存。"
    )
    replies.append(LLMResponse(answer))
    result = await chat.send(text)
    assert raw.await_count == 1 and raw.await_args.kwargs["json_mode"] is False
    assert fact in raw.await_args.kwargs["user_prompt"]
    if case == "letter":
        saved = chat.mail.outbox.get(result["outbox"]["id"])
        assert saved["body_text"] == body and saved["to"] == ["owner@example.test"]
        assert saved["requires_review"] and saved["status"] == "draft"
        assert not review.await_count
    else:
        assert not chat.mail.outbox.list()
        assert review.await_count == (case != "exact")
        shown = result["messages"][-1]["content"]
        assert shown.count("本次没有创建或发送邮件") == 1
        assert result["assist"]["status"] == (
            "paused" if case == "unverified" else "partial"
        )
        if case == "exact":
            assert native_frontdesk._DRAFT_FAILURE not in shown
        elif case == "compound":
            assert answer in shown


@pytest.mark.parametrize(
    "case", ["format", "duplicate", "incomplete", "foreign_recipient"]
)
async def test_native_writer_format_before_commit(native, monkeypatch, case):
    from local_host import ai

    chat, replies, wire, _ = native
    fact = await _writer_project(chat, monkeypatch)
    quote = "抬头用公司中英文名"
    text = f"写邮件给owner@example.test汇报 ABC 进展，{quote}。"
    args = dict(request_quote=text, draft_intent="new", project="D1")
    replies.extend([call("draft", **args), LLMResponse("请核对。")])
    body = "星河 · Star River\n您好，\n材料正在核对。"
    content = (
        json.dumps(
            dict(
                action="draft",
                subject="星河 · Star River 进展",
                body_text=body,
                heading=dict(quote=quote, relation=1),
            ),
            ensure_ascii=False,
        ).replace("\\n", "\n")[:-1]
        + ",}"
    )
    if case == "duplicate":
        content = content[:-1] + '"body_text":"不同的正文"}'
    elif case == "incomplete":
        content = content[:-3]
    elif case == "foreign_recipient":
        content = content[:-1] + '"to":["other@example.test"]}'
    raw = AsyncMock(return_value=ai._ModelReply(content, "stop"))
    monkeypatch.setattr(ai, "_request_chat_model", raw)
    monkeypatch.setattr(mail_chat, "call_structured_model", ai.call_structured_model)
    # Keep the real structured writer parser separate from the post-failure review.
    review = AsyncMock(return_value={"verdict": "ok"})
    monkeypatch.setattr(ai, "call_structured_model", review)
    result = await chat.send(text, run_id="6" * 32)
    assert "writer_confirmed" in str(wire[0]["messages"])
    assert fact in raw.await_args.kwargs["user_prompt"]
    if case == "format":
        saved = chat.mail.outbox.get(result["outbox"]["id"])
        assert saved["body_text"] == body and saved["to"] == ["owner@example.test"]
        assert saved["status"] == "draft" and saved["requires_review"]
        assert (await chat.send(text, run_id="6" * 32))["replayed"]
        assert len(chat.mail.outbox.list()) == 1
    else:
        assert not result.get("outbox") and not chat.mail.outbox.list()
    assert raw.await_count == 1
    assert review.await_count == int(
        case in ("duplicate", "incomplete")
        and callable(getattr(native_frontdesk.harness, "failed_no_effect", None))
    )


@pytest.mark.parametrize(
    "case",
    [
        "listed",
        "reversed",
        "quoted",
        "negated",
        "stale",
        "bad_order",
        "wrong_quote",
        "ambiguous",
        "unconfirmed",
        "one_name",
        "subject",
        "injected",
    ],
)
async def test_verified_heading_at_first_save(native, monkeypatch, case):
    from local_host import ai
    from test_frontdesk import action

    chat, replies, _, writer = native
    await _writer_project(chat, monkeypatch)
    if case == "ambiguous":
        await chat.personal.change(
            action(
                chat.personal,
                "save",
                kind="relationship",
                project="alpha",
                text="飞羽的英文名是 Feather",
            )
        )
    quote = {
        "quoted": "对方说“抬头用公司中英文名”",
        "negated": "不要在抬头列两个名称",
        "subject": "主题写两个名称",
        "reversed": "抬头用公司英文名和中文名",
    }.get(case, "抬头用公司中英文名")
    text = f"写邮件给owner@example.test汇报 ABC 进展，{quote}。"
    replies.extend(
        [
            call(
                "draft",
                request_quote=text.split("，")[0],
                draft_intent="new",
                project="D1",
            ),
            LLMResponse("请核对。"),
        ]
    )
    body = ("星河" if case == "one_name" else "您好") + "，\nStar River 正在核对材料。"
    writer.return_value = dict(action="draft", subject="申请进展", body_text=body)
    verdict = dict(
        need="both", place="heading", quote=quote, relation=1, prefix_order="listed"
    )
    if case == "quoted":
        verdict["quote"] = "抬头用公司中英文名"
    if case == "negated":
        verdict = {"need": "negated"}
    if case == "subject":
        verdict["place"] = "subject"
    if case == "unconfirmed":
        verdict.pop("prefix_order")
    if case == "wrong_quote":
        verdict["quote"] = "抬头"
    if case in ("bad_order", "reversed"):
        verdict["prefix_order"] = case
    if case == "injected":
        verdict["prefix"] = "恶意插入"

    async def review(*args, **kwargs):
        if case == "stale":
            await chat.personal.change(action(chat.personal, "pause"))
        return verdict

    judge = AsyncMock(side_effect=review)
    monkeypatch.setattr(ai, "call_structured_model", judge)
    if case == "stale":
        with pytest.raises(
            native_frontdesk.ScreeningError, match="mail_selection_changed"
        ):
            await chat.send(text, run_id="7" * 32)
        assert not chat.mail.outbox.list()
        return
    result = await chat.send(text, run_id="7" * 32)
    saved = chat.mail.outbox.get(result["outbox"]["id"])
    expected = {"listed": "星河 · Star River", "reversed": "Star River · 星河"}.get(
        case
    )
    assert saved["body_text"] == (expected + "\n" + body if expected else body)
    assert saved["subject"] == "申请进展" and saved["to"] == ["owner@example.test"]
    assert saved["status"] == "draft" and saved["requires_review"]
    if expected:
        assert result["assist"]["content_status"] == "prefixed"
    elif case != "negated":
        assert result["assist"]["status"] == "partial"
    assert (await chat.send(text, run_id="7" * 32))["replayed"]
    assert len(chat.mail.outbox.list()) == writer.await_count == judge.await_count == 1


async def test_correction(native):
    chat, replies, wire, writer = native
    first = "请替我给 owner@example.test 准备一封信，内容接下来补充。"
    text = "改给 other@example.test，就说周三见。"
    replies.extend(
        [
            LLMResponse(
                "",
                [ToolCall("ask", "request_user_input", {"question": "要传达什么？"})],
                "tool_calls",
            ),
            call("draft", request_quote=text, draft_intent="continue"),
            LLMResponse("已交付"),
        ]
    )
    opened = await chat.send(first)
    assert opened["frontdesk"] == "clarify"
    assert opened["assist"]["status"] == "waiting_input"
    assert opened["messages"][-1]["content"] == "要传达什么？"
    result = await chat.send(text)
    assert result["outbox"]["to"] == ["other@example.test"]
    assert any(m.role == "user" and m.content == first for m in wire[1]["messages"])
    assert writer.await_args.kwargs["payload"]["writing_instructions"] == [first]
    assert writer.await_count == 1


@pytest.mark.parametrize("change", ["supplement", "redirect", "cancel", "new"])
async def test_natural_wait_user_only_handoff(native, monkeypatch, change):
    chat, replies, wire, writer = native
    first = "请替我给 owner@example.test 准备一封信，内容接下来补充。"
    replies.append(LLMResponse("好的，我等你补充。"))
    assert (await chat.send(first))["frontdesk"] == "answer"
    text = "就讲验收进度。"
    proposal = dict(draft_intent="continue", prior_quote=first, request_quote=text)
    if change in ("redirect", "cancel"):
        text = "改给 reviewer@example.test，不再发给原来的地址。就讲验收进度。"
        if change == "cancel":
            text += "先不要写。"
        proposal.update(
            recipient="reviewer@example.test",
            request_quote="改给 reviewer@example.test",
            exclude_quote="不再发给原来的地址",
        )
        replies.append(call("project", query="验收"))
    elif change == "new":
        text = "另外给 other@example.test 写一封周五会议邀请。"
        proposal = dict(draft_intent="new", request_quote=text)
    verifier = AsyncMock(return_value="continue")
    monkeypatch.setattr(native_frontdesk, "resolve_continuity", verifier)
    replies.extend([call("draft", **proposal), LLMResponse("完成")])
    result = await chat.send(text)
    assert verifier.await_count == int(change == "redirect")
    if change == "cancel":
        assert not chat.mail.outbox.list()
        writer.assert_not_awaited()
        return
    target = {"supplement": "owner", "redirect": "reviewer", "new": "other"}[change]
    assert result["outbox"]["to"] == [target + "@example.test"]
    assert result["outbox"]["requires_review"]
    if change == "new":
        assert first not in str(writer.await_args.kwargs["payload"])
    else:
        assert writer.await_args.kwargs["payload"]["writing_instructions"] == [first]


@pytest.mark.skipif(
    not hasattr(native_frontdesk.harness, "revise"), reason="requires proposal feedback"
)
@pytest.mark.parametrize(
    "case", ["direct", "read", "unsure", "changed", "cancel", "wrong_quote"]
)
async def test_redirect_can_repair_a_missing_quote_only(native, monkeypatch, case):
    from local_host import writing_task

    chat, replies, _, writer = native
    first = "请替我给 owner@example.test 准备一封信，内容接下来补充。"
    replies.append(
        LLMResponse(
            "",
            [ToolCall("ask", "request_user_input", {"question": "要写什么？"})],
            "tool_calls",
        )
    )
    assert (await chat.send(first))["assist"]["status"] == "waiting_input"
    quote = "改给 reviewer@example.test"
    exclude = "不再发给原来的地址"
    text = f"{quote}，{exclude}。就讲验收进度。"
    if case == "cancel":
        text += "先不要写。"
    verifier = AsyncMock(
        return_value={
            "relation": "unsure" if case == "unsure" else "continue",
            "quote": quote,
        }
    )
    monkeypatch.setattr(writing_task, "call_structured_model", verifier)
    if case != "direct":
        replies.append(call("project", query="验收"))
    proposal = dict(
        draft_intent="continue",
        prior_quote=first,
        request_quote=quote,
        recipient="reviewer@example.test",
    )
    if case == "wrong_quote":
        proposal["exclude_quote"] = "并非用户原话"
    replies.append(call("draft", **proposal))
    corrected = dict(proposal, exclude_quote=exclude)
    if case == "changed":
        corrected["recipient"] = "owner@example.test"
    replies.extend([call("draft", **corrected), LLMResponse("请核对。")])
    result = await chat.send(text)
    events = chat._load_state()["native_log"]["events"]
    feedback = [
        e["result"]
        for e in events
        if e["type"] == "tool.completed" and e["result"]["status"] == "needs_revision"
    ]
    assert len(feedback) == int(case not in {"cancel", "wrong_quote"})
    assert all(item["executed"] is False for item in feedback)
    assert verifier.await_count == int(case in {"read", "unsure"})
    rows = chat.mail.outbox.list()
    if case in {"direct", "read"}:
        assert result["assist"]["status"] == "completed"
        assert result["outbox"]["requires_review"]
        assert [row["to"] for row in rows] == [["reviewer@example.test"]]
        writer.assert_awaited_once()
    else:
        assert result["assist"]["status"] == "blocked" and not rows
        writer.assert_not_awaited()


async def test_existing_memory_receipt_is_not_a_write(native, monkeypatch):
    if not callable(getattr(native_frontdesk.harness, "unchanged", None)):
        pytest.skip("requires verified unchanged support")
    from local_host import personal

    chat, replies, wire, writer = native
    group = dict(id="alpha", name="项目甲", status="核对", tasks=[], sources=[])
    monkeypatch.setattr(chat.personal, "groups", lambda: [group])
    fact = "星河的英文名是 Star River"
    text = "请记住，项目甲中" + fact + "。"
    model = AsyncMock(
        return_value={
            "items": [
                dict(
                    kind="relationship",
                    project="alpha",
                    text=fact,
                    quote=fact,
                    confidence="high",
                )
            ]
        }
    )
    monkeypatch.setattr(personal, "call_structured_model", model)
    await chat.personal.remember(text, [])
    before = chat.personal.state()
    observed = []
    states = []
    lookup = native_frontdesk.WorkspacePorts.lookup
    from agentctl.embed.harness import NativeHarnessClient

    invoke = NativeHarnessClient.invoke

    async def capture(self, **kwargs):
        result = await invoke(self, **kwargs)
        states.append(result)
        return result

    async def check_original_key(self, req):
        result = await lookup(self, req)
        observed.append((self, req, result))
        assert (await lookup(self, dict(req, action_id="unrelated"))) == {
            "status": "unknown"
        }
        return result

    monkeypatch.setattr(native_frontdesk.WorkspacePorts, "lookup", check_original_key)
    monkeypatch.setattr(NativeHarnessClient, "invoke", capture)
    replies.extend([call("remember", request_quote=text), LLMResponse("已核对。")])
    result = await chat.send(text)
    assert result["assist"]["status"] == "completed"
    ((driver, req, verified),) = observed
    assert verified["status"] == "unchanged" and chat.personal.state() == before
    assert (await lookup(driver, req)) == verified
    assert await lookup(driver, {**req, "turn_id": "x" * 32}) == {"status": "unknown"}
    assert states[0]["unchanged_receipts"] == [verified["receipt"]]
    assert not states[0]["effect_receipts"]
    assert "没有重复保存" in result["messages"][-1]["content"]
    assert not result["messages"][-1].get("action_receipts")
    assert "unchanged" in wire[-1]["messages"][-1].content
    writer.assert_not_awaited()
    log = chat._load_state()["native_log"]
    assert log["requires_unchanged"]
    monkeypatch.delattr(native_frontdesk.harness, "unchanged")
    with pytest.raises(native_frontdesk.ScreeningError, match="chat_thread_changed"):
        native_frontdesk.ConversationEvents(driver.ws).load(log["key"])


async def test_host_bound_single_draft_has_no_followup_call(native):
    """A controlled host request, independent of any browser or model-supplied scope."""
    from local_host.mail_outbox import draft_request, draft_request_id
    from local_host.workspace_assist import ReadSession
    from local_host.writing_task import prepare

    chat, replies, wire, writer = native
    text = "写邮件给 owner@example.test 提醒周五验收"
    state = chat._load_state()
    request = "c" * 32
    with draft_request(chat, state, request, text, {}, None):
        ws = ReadSession(chat, state, chat.personal.state(), [])
        prepare(ws, text, [], False)
        ports = native_frontdesk.WorkspacePorts(ws, text, {})
        goals = {native_frontdesk.cache_key(ports.scope, draft_request_id()): request}
        replies.append(call("draft", request_quote=text, draft_intent="new"))
        report = {}
        route, answer = await ports.run(request, report, goals=goals)
        assert route == "draft_task" and "尚未发送" in answer
        assert report["stop_reason"] == "host_verified"
        assert writer.await_count == len(wire) == len(chat.mail.outbox.list()) == 1


async def test_open_request_keeps_final_answer_step(native):
    chat, replies, wire, _ = native
    text = "写邮件给 owner@example.test 提醒周五验收，另外解释为什么要验收。"
    replies.extend(
        [
            call("draft", request_quote=text, draft_intent="new"),
            LLMResponse("目的是核实是否满足交付条件。"),
        ]
    )
    result = await chat.send(text)
    assert len(wire) == 2
    assert result["outbox"]["status"] == "draft"
    assert "核实是否满足交付条件" in result["messages"][-1]["content"]


async def test_untrusted_read_cannot_grant_write(native):
    chat, replies, _, writer = native
    text = "查一下验收邮件。"
    replies.extend(
        [
            call("search", query="验收"),
            call("draft", request_quote=text, draft_intent="new"),
            LLMResponse("已写"),
        ]
    )
    assert (await chat.send(text))["frontdesk"] == "blocked"
    assert not chat.mail.outbox.list()
    writer.assert_not_awaited()


async def test_denial_stops_batch_on_hardened_driver(native):
    import agentctl

    if agentctl.__version__.endswith(("harness.20261218.1", "harness.20261218.2")):
        pytest.skip("driver predates terminal denial")
    chat, replies, wire, writer = native
    text = "只查，不要起草。"
    response = call("draft", request_quote=text, draft_intent="new")
    response.tool_calls.append(ToolCall("more", "mailhub_project", {"query": ""}))
    replies.append(response)
    result = await chat.send(text)
    assert result["frontdesk"] == "blocked"
    assert result["assist"]["host_read_calls"] == 0
    assert len(wire) == 1
    writer.assert_not_awaited()
    events = chat._load_state()["native_log"]["events"]
    assert [e["result"]["status"] for e in events if e["type"] == "tool.completed"] == [
        "denied",
        "not_executed",
    ]


async def test_legacy_history_and_first_read(native, monkeypatch):
    chat, replies, _, writer = native
    first = "给 owner@example.test 写一封邮件汇报验收进度。"
    state = chat._load_state()
    state["messages"].extend(
        [chat._new_message("user", first), chat._new_message("assistant", "等待补充")]
    )
    chat._save_state(state)
    text = "按前文再生成一次草稿，我自己点发送。"
    check = AsyncMock(return_value="continue")
    monkeypatch.setattr(native_frontdesk, "resolve_continuity", check)
    replies.extend(
        [
            call("project", query="验收"),
            call("draft", request_quote=text, draft_intent="continue"),
            LLMResponse("已保存"),
        ]
    )
    result = await chat.send(text)
    check.assert_awaited_once()
    assert result["outbox"]["to"] == ["owner@example.test"]
    assert writer.await_count == 1


async def test_final_gateway_failure_keeps_draft(native):
    from local_host.ai import GatewayError

    chat, replies, _, writer = native
    text = "给 owner@example.test 写一封邮件汇报验收进度。"
    replies.extend(
        [
            call("draft", request_quote=text, draft_intent="new"),
            GatewayError("model_gateway_timeout"),
        ]
    )
    result = await chat.send(text)
    assert result["outbox"]["status"] == "draft"
    assert result["assist"]["stop_reason"] == "model_gateway_timeout"
    assert writer.await_count == 1


@pytest.mark.parametrize("change", ["none", "turn", "receipt", "revision"])
async def test_review_preview_precedes_timeout_and_requires_current_receipt(
    native, monkeypatch, change
):
    from agentctl.embed.harness import NativeHarnessClient
    from local_host import screening_routes
    from local_host.ai import GatewayError

    chat, replies, wire, writer = native
    monkeypatch.setattr(screening_routes, "ScreeningChat", lambda *a, **kw: chat)
    router = screening_routes.build_screening_routes(chat.service, chat.mail.outbox)
    poll = next(
        r.endpoint for r in router.routes if getattr(r, "name", None) == "review_status"
    )
    run = "f" * 32
    text = "给 owner@example.test 写一封邮件汇报验收进度，再说明尚待确认的事项。"
    replies.append(call("draft", request_quote=text, draft_intent="new"))
    gateway = native_frontdesk.NativeGateway(None)
    invoke = NativeHarnessClient.invoke
    status = NativeHarnessClient.status
    lookup = chat.mail.outbox.request_draft
    seen = []

    async def summary(**kwargs):
        if not wire:
            assert "draft_id" not in await poll(run, "status")
            return await gateway(**kwargs)
        assert not (await poll("a" * 32, "status"))["running"]
        progress = await poll(run, "status")
        record = chat.mail.outbox.get(progress["draft_id"])
        assert record["status"] == "draft" and record["requires_review"]
        assert progress["committing"] and "draft_preview" not in progress
        assert not (await poll(run, "cancel"))["running"]
        assert (await poll(run, "status"))["draft_id"] == record["id"]
        assert record["body_text"] and "body_text" not in progress
        seen.append(record["id"])
        raise GatewayError("model_gateway_timeout")

    def alter(state):
        if change == "turn":
            state["turn_id"] = "other"
        if change == "receipt":
            state["effect_receipts"] = ["other"]
        if change == "revision":
            record, checkpoint = lookup()
            monkeypatch.setattr(
                chat.mail.outbox,
                "request_draft",
                lambda: (dict(record, revision="other"), checkpoint),
            )
        return state

    async def inspect(client, **kwargs):
        return alter(await status(client, **kwargs))

    async def intercept(client, **kwargs):
        return alter(await invoke(client, **kwargs))

    monkeypatch.setattr(native_frontdesk, "NativeGateway", lambda *a, **kw: summary)
    monkeypatch.setattr(NativeHarnessClient, "status", inspect)
    monkeypatch.setattr(NativeHarnessClient, "invoke", intercept)
    if change == "turn":
        with pytest.raises(
            native_frontdesk.ScreeningError, match="chat_thread_changed"
        ):
            await chat.send(text, run_id=run)
        assert writer.await_count == len(seen) == len(chat.mail.outbox.list()) == 1
        return
    result = await chat.send(text, run_id=run)
    assert result["assist"]["status"] == "paused"
    assert not (await poll(run, "status"))["running"]
    if change == "none":
        assert result["outbox"]["id"] == seen[0]
        assert "其他要求尚未确认" in chat.history()[-1]["content"]
        assert (await chat.send(text, run_id=run))["replayed"]
    else:
        assert result["frontdesk"] == "blocked" and not result.get("outbox")
    assert writer.await_count == len(seen) == len(chat.mail.outbox.list()) == 1


@pytest.mark.skipif(
    "projection" not in native_frontdesk.NativeHarness.__dataclass_fields__,
    reason="Requires harness.6 status and readback counters",
)
@pytest.mark.parametrize(
    "error_code", ["model_gateway_timeout", "model_gateway_unreachable"]
)
async def test_failed_summary_can_be_inspected_without_replaying_draft(
    native, monkeypatch, error_code
):
    from agentctl.embed.harness import NativeHarnessClient, model_attempt
    from local_host.ai import GatewayError

    chat, replies, wire, writer = native
    text = "给 owner@example.test 写一封邮件汇报验收进度。"
    replies.extend(
        [
            call("draft", request_quote=text, draft_intent="new"),
            GatewayError(error_code),
        ]
    )
    gateway = native_frontdesk.NativeGateway(None)
    invoke = NativeHarnessClient.invoke
    state = {}

    async def metered(**kwargs):
        with model_attempt() as attempt:
            result = await gateway(**kwargs)
            attempt.finish({"prompt_tokens": 100, "completion_tokens": 12})
            return result

    async def inspect_failure(client, **kwargs):
        try:
            result = await invoke(client, **kwargs)
            assert result["status"] == "paused" and result["reason"] == "gateway_failed"
            assert len(result["effect_receipts"]) == 1
            assert result["attempts"][-1]["input_tokens"] is None
            return result
        finally:
            state.update(
                await client.status(thread_id=kwargs["thread_id"], after_revision=0)
            )

    monkeypatch.setattr(
        native_frontdesk, "NativeGateway", lambda config, **kwargs: metered
    )
    monkeypatch.setattr(NativeHarnessClient, "invoke", inspect_failure)
    result = await chat.send(text)
    assert result["outbox"]["status"] == "draft"
    assert (
        result["assist"]["status"] == "paused"
        and result["assist"]["stop_reason"] == error_code
    )
    assert "其他要求尚未确认" in chat.history()[-1]["content"]
    assert writer.await_count == len(state["effect_receipts"]) == 1
    assert writer.await_args.kwargs["writer_deadline"] > 0
    assert len(wire) == state["model_calls"] == 2
    assert [a["input_tokens"] for a in state["attempts"]] == [100, None]
    assert any(e["type"] == "model.failed" for e in state["events"])


@pytest.mark.parametrize("case", ["invalid", "timeout", "claim", "review_unavailable"])
async def test_terminal_writer_failure_does_not_authorize_a_retry(
    native, monkeypatch, case
):
    from local_host import ai

    chat, replies, wire, writer = native
    text = "给 owner@example.test 写一封周三例会通知，供我过目。"
    if case == "timeout":
        writer.side_effect = ai.GatewayError("model_gateway_timeout")
    else:
        writer.return_value = {}
    verdicts = {
        "claim": ["false_claim", "ok"],
        "review_unavailable": ["unknown"],
    }.get(case, ["ok"])
    review = AsyncMock(side_effect=[{"verdict": v} for v in verdicts])
    monkeypatch.setattr(ai, "call_structured_model", review)
    replies.extend(
        [
            call(
                "draft",
                request_quote=text,
                draft_intent="new",
                recipient="owner@example.test",
            ),
            LLMResponse("草稿已保存。" if case == "claim" else "这次未保存。"),
            LLMResponse("草稿未保存。"),
        ]
    )
    result = await chat.send(text)
    assert writer.await_count == 1 and not chat.mail.outbox.list()
    assert "已保存" not in result["messages"][-1]["content"]
    terminal = case != "timeout" and callable(
        getattr(native_frontdesk.harness, "failed_no_effect", None)
    )
    observed = json.loads(wire[1]["messages"][-1].content)
    assert (observed.get("effect") == "not_committed") is terminal
    if terminal:
        assert observed["retryable"] is False
        assert review.await_count == len(verdicts)
        assert result["assist"]["status"] == (
            "paused" if case == "review_unavailable" else "partial"
        )
    else:
        review.assert_not_awaited()


async def test_committed_draft_survives_lost_insert_reply(native, monkeypatch):
    chat, replies, _, writer = native
    text = "写邮件给owner@example.test提醒周五验收"
    replies.extend(
        [call("draft", request_quote=text, draft_intent="new"), LLMResponse("完成")]
    )
    insert = chat.mail.outbox.draft

    async def lost(**kwargs):
        await insert(**kwargs)
        raise TimeoutError

    monkeypatch.setattr(chat.mail.outbox, "draft", lost)
    result = await chat.send(text, run_id="a" * 32)
    assert result["outbox"]["status"] == "draft"
    assert (await chat.send(text, run_id="a" * 32))["replayed"]
    assert len(chat.mail.outbox.list()) == writer.await_count == 1


async def test_revision_invalidates_mock_delivery_control(native):
    """Only the fixture declares a mock external operation. There is no transport."""
    from dataclasses import replace
    from agentctl.embed.harness import Approval
    from local_host.workspace_assist import ReadSession
    from local_host.writing_task import prepare

    chat, replies, _, _ = native
    draft = await chat.mail.outbox.draft(
        to=["owner@example.test"], subject="安排", body_text="周三"
    )
    key = draft["id"]
    workspace = ReadSession(chat, chat._load_state(), chat.personal.state(), [])
    prepare(workspace, "申请发送", [], False)
    ports = native_frontdesk.WorkspacePorts(workspace, "申请发送", {})
    delivery = AsyncMock()

    async def authorize(req):
        record = chat.mail.outbox.get(key)
        return dict(
            work_item_id=key,
            brief_version=str(record["revision"]),
            policy_id="fixture",
            binding=native_frontdesk.cache_key(record),
            preview="仅模拟",
            confirmed=False,
        )

    row = native_frontdesk.tool("mock", "仅模拟", {}, [], "draft")
    row.update(side_effect_class="external", confirmation_policy="explicit")
    config = replace(
        ports.ports(),
        grants=["workspace.draft"],
        catalog=lambda tenant: [row],
        authorize=authorize,
        execute=delivery,
    )
    client = native_frontdesk.connect(config, mode="assist", asynchronous=True)
    thread = workspace.state["thread_id"]
    replies.append(call("mock"))
    result = await client.invoke(thread_id=thread, request_id="post", text="申请发送")
    assert result["status"] == "waiting_approval"
    a = result["approval"]
    changed = chat.mail.outbox.update(
        key, draft["revision"], draft["to"], draft["subject"], "周四"
    )
    replies.append(LLMResponse("仍未发送"))
    await client.invoke(thread_id=thread, request_id="edit", text="改成周四，先不发")
    with pytest.raises(ValueError, match="stale_approval"):
        await client.invoke(
            thread_id=thread,
            request_id="old",
            control=Approval(a["approval_id"], True, a["expected_revision"]),
        )
    assert changed["body_text"] == "周四" and changed["status"] == "draft"
    delivery.assert_not_awaited()
    await client.close()


async def test_old_client_and_unified_conversation(native, monkeypatch):
    from local_host.conversations import ConversationAction
    from local_host.ai import native_enabled, e7_default

    chat, replies, wire, _ = native
    monkeypatch.delenv("MAILHUB_FRONTDESK_ENGINE")
    old = chat.snapshot()["conversation"]
    assert "trial_available" not in old
    assert native_enabled(chat._load_state()) == e7_default()
    trial = chat.manage(
        ConversationAction(
            action="new",
            current=old["id"],
            view="projects",
            native_trial=True,
            keep_empty=True,
        )
    )["conversation"]
    assert "native_trial" not in trial and trial["id"] != old["id"]
    replies.extend([call("search", query="验收"), LLMResponse("待确认 [1]")])
    result = await chat.send("查验收邮件")
    assert result["assist"]["engine"] == "native" and len(wire) == 2
    ordinary = chat.manage(ConversationAction(action="new", current=trial["id"]))[
        "conversation"
    ]
    assert "native_trial" not in ordinary
    assert native_enabled(chat._load_state()) == e7_default()
    chat.manage(
        ConversationAction(action="open", current=ordinary["id"], target=trial["id"])
    )
    assert native_enabled(chat._load_state())
