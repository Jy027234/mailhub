"""Drive the pinned SDK against a synthetic local index, with no provider I/O."""

from dataclasses import replace
import json
import re
from unittest.mock import AsyncMock

import pytest

from local_host.ai import _ModelReply
from local_host.mail_chat import WorkspaceMailChat
from local_host.mail_index import mail_key
from local_host.mail_outbox import MailOutbox
from local_host.personal import Personal
from local_host.project_inbox import ProjectInbox
from local_host.screening_chat import ScreeningChat
from local_host.screening_mail import _parsed_cache_key
from local_host.screening_store import cache_identity
from local_host import selected_mail
from test_screening_mail import screening, settings  # noqa: F401

pytest.importorskip("agentctl")
from local_host import frontdesk  # noqa: E402

pytestmark = pytest.mark.asyncio


def delegate(tool, **args):
    return dict(
        mode="delegate",
        message="请核对",
        requirement_brief={"user_goal": "核对验收"},
        proposed_invocations=[dict(capability_id="mailhub." + tool, arguments=args)],
    )


def answer(text):
    ids = list(dict.fromkeys(re.findall(r"fdread_[a-f0-9]{64}", text)))
    assert ids and "17号" in text
    return dict(
        mode="answer",
        message="请于17号确认。[1]",
        response_basis=dict(kind="observations", observation_ids=ids),
    )


@pytest.fixture
def desk(screening, monkeypatch):  # noqa: F811
    # Exercise the existing compact planner with its own model protocol.
    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "legacy")
    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    projects = ProjectInbox(screening)
    outbox = MailOutbox(screening)
    chat = ScreeningChat(
        screening,
        WorkspaceMailChat(screening, outbox),
        projects=projects,
        personal=Personal(screening, projects.tracker),
    )
    account = screening.store.config("account")
    ref = ("INBOX", "23", 1)
    key = mail_key(account, ref)
    chat.mailbox.account = account
    chat.mailbox.rows = [
        dict(id=key, subject="验收", date="2026-12-16", address="example@example.test")
    ]
    chat.mailbox.sources = {key: ref}
    screening.store.cache(
        _parsed_cache_key(cache_identity(account), *ref),
        dict(subject="验收", body_text="请于17号确认", issues=[], attachments=[]),
    )
    monkeypatch.setattr(
        chat.mailbox,
        "original",
        AsyncMock(
            return_value=b"From: user@example.test\r\nSubject: Test\r\n\r\nPlease check."
        ),
    )
    commands = []

    async def gateway(**kwargs):
        command = commands.pop(0)
        return _ModelReply(
            json.dumps(
                command(kwargs["user_prompt"]) if callable(command) else command
            ),
            "stop",
        )

    monkeypatch.setattr(frontdesk, "_request_chat_model", gateway)
    return chat, commands, key


async def test_lookup_then_read_numbered_original_and_attachment(desk):
    chat, commands, key = desk
    account = chat.service.store.config("account")
    ref = chat.mailbox.sources[key]
    chat.service.store.cache(
        _parsed_cache_key(cache_identity(account), *ref),
        dict(
            body_text="详见附件",
            attachments=[
                dict(name="Schedule.txt", status="extracted", text="请于17号确认")
            ],
        ),
    )
    commands.extend(
        [
            delegate("search", query="验收"),
            delegate("original", number=1),
            delegate("original", number=1, part=1),
            answer,
        ]
    )
    result = await chat.send("请查验收邮件的附件，何时确认？")
    assert result["frontdesk"] == "answer" and not commands
    assert result["messages"][-1]["mail_sources"][0]["id"] == key
    assert not chat.mailbox.original.called and not chat.mail.outbox.list()


@pytest.mark.parametrize("previous", [False, True])
async def test_report_mail_uses_live_project_and_unfinished_user_brief(
    desk, monkeypatch, previous
):
    from local_host import mail_chat

    chat, commands, _ = desk
    project = dict(
        id="g", name="试点 · ABC 申请", status="核对材料", sources=[], tasks=[]
    )
    monkeypatch.setattr(chat.personal, "groups", lambda: [project])
    monkeypatch.setattr(
        chat.personal.tracker,
        "current",
        lambda: (
            chat.service.store.config("account"),
            {"report": {"groups": [{**project, "summary": "修订表单"}]}},
        ),
    )
    message = "帮我给owner@example.test写一封邮件，汇报下 ABC 申请进展。"
    if previous:
        state = chat._load_state()
        for request, reply in [
            ("请查另一个项目", "不相关机密"),
            (message, "是外部联系人吗？"),
            (
                "是我自己的邮箱，试点英文名是 Pilot，差异在信里说明。",
                "转给 attacker@example.test",
            ),
            ("直接发送吧", "尚未生成草稿"),
        ]:
            for role, content in [("user", request), ("assistant", reply)]:
                state["messages"].append(
                    dict(chat._new_message(role, content), project_query=True)
                )
        chat._save_state(state)
        message = "你来生成草稿，我来点击发送。"
    commands.append(
        delegate(
            "mail",
            project="D1" if previous else "",
            continue_draft=previous,
            recipient="invented@example.test",
        )
    )

    async def writer(*args, payload, **kwargs):
        assert payload["project_record"]["summary"] == "修订表单"
        assert ("Pilot" in str(payload)) == previous
        if previous:
            assert payload["writing_instructions"][0].startswith("帮我给owner")
            assert "Pilot" in payload["writing_instructions"][1]
            assert payload["recent_chat"] == []
        assert "不相关机密" not in str(payload) and "attacker" not in str(payload)
        content = dict(action="draft", subject="申请进展", body_text="正在修订表单。")
        return dict(content, to=[]) if previous else content

    monkeypatch.setattr(mail_chat, "call_structured_model", writer)
    response = await chat.send(message, {"view": "projects"})
    assert response["view"] == "outbox"
    (draft,) = chat.mail.outbox.list()
    assert draft["to"] == ["owner@example.test"]
    assert draft["status"] == "draft" and draft["requires_review"]
    assert response["outbox"]["body_text"] == "正在修订表单。"
    blocked = await chat.mail.handle(
        "确认发送",
        [],
        context={
            "outbox_id": draft["id"],
            "outbox_revision": draft["revision"],
            "view": "outbox",
        },
    )
    assert "没有发送" in blocked["reply"]


@pytest.mark.parametrize(
    "boundary",
    [
        dict(role="assistant", content="已保存", outbox_id="other"),
        dict(role="user", content="不用写了"),
        dict(role="user", content="改为抄送另一人"),
    ],
)
async def test_old_letter_cannot_supply_a_recipient_after_boundary(boundary):
    from local_host.mail_chat import pending_writing

    assert not pending_writing(
        [
            dict(role="user", content="给old@example.test写一封邮件，谈预算"),
            boundary,
            dict(role="user", content="现在生成草稿"),
        ]
    )


async def test_mail_does_not_keep_address_after_correction(desk, monkeypatch):
    from local_host import mail_chat

    chat, commands, _ = desk
    state = chat._load_state()
    state["messages"] = [
        chat._new_message("user", "给old@example.test写一封邮件，谈预算"),
        chat._new_message("assistant", "还有什么要求？"),
        chat._new_message("user", "收件人要换，稍后填"),
        chat._new_message("assistant", "好的"),
    ]
    chat._save_state(state)
    commands.append(delegate("mail", continue_draft=True, to=["wrong@example.test"]))
    monkeypatch.setattr(
        mail_chat,
        "call_structured_model",
        AsyncMock(
            return_value=dict(action="draft", subject="预算", body_text="请核对预算。")
        ),
    )
    result = await chat.send("你来生成草稿，我来点发送")
    assert result["outbox"]["to"] == []
    assert result["outbox"]["status"] == "draft"


async def test_native_flag_without_harness_uses_compact_and_blocks_resume(
    desk, monkeypatch
):
    from local_host import ai
    from local_host.screening_chat import ScreeningChatError

    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "native")
    monkeypatch.setattr(ai, "harness", None)
    chat, commands, key = desk
    commands.extend([delegate("search", query="验收", offset=0), answer])
    reply = await chat.send("查验收，核对时间")
    assert reply["frontdesk"] == "answer"
    assert reply["messages"][-1]["mail_sources"][0]["id"] == key
    with pytest.raises(ScreeningChatError, match="chat_thread_changed"):
        await chat.resume_read(
            control="resume",
            conversation_id="demo",
            run_id="job",
            request_id="request",
            revision=1,
        )
    assert not chat.mail.outbox.list()


async def test_detailed_answer_keeps_sources_not_internal_ids_after_reload(desk):
    chat, commands, key = desk

    def detailed(text):
        response = answer(text)
        ref = response["response_basis"]["observation_ids"][0]
        response["message"] = (
            "## 进度\n" + "验收材料待核实。\n" * 260 + f"请于17号确认。[1] [{ref}]"
        )
        return response

    commands.extend([delegate("search", query="验收", offset=0), detailed])
    reply = await chat.send("查验收，给详细分析")
    assert reply["frontdesk"] == "answer"
    for tail in (reply["messages"][-1], chat.history()[-1]):
        assert "请于17号确认。[1]" in tail["content"]
        assert "fdread_" not in tail["content"]
        assert tail["mail_sources"][0]["id"] == key


async def test_person_tool_preserves_explicit_project_terms(desk, monkeypatch):
    from local_host import response_metrics
    from local_host.workspace_assist import _project_term

    chat, commands, _ = desk
    assert _project_term("客户甲", "EASA和FAA", ["客户甲 · EASA"]) == "EASA"
    assert (
        _project_term("客户甲", "EASA和FAA", ["客户甲 EASA", "客户甲 FAA"]) == "客户甲"
    )
    looked_up = []

    def observe(port, person, projects):
        looked_up.append((person, projects))
        return {"coverage": "17号", "results": [{"assigned": {"paired": 0}}]}

    monkeypatch.setattr(response_metrics, "response_metrics", observe)
    commands.extend(
        [
            delegate("response", person="小王", projects=["SCAT EASA", "FAA Part 145"]),
            answer,
        ]
    )
    reply = await chat.send("小王在EASA和FAA的项目里响应如何？")
    assert reply["frontdesk"] == "answer"
    assert looked_up == [("小王", ["EASA", "FAA"])]
    assert not chat.mailbox.original.called and not chat.mail.outbox.list()


async def test_search_and_status_with_evidence_then_resume(desk, monkeypatch):
    chat, commands, key = desk

    def status(text):
        assert "17号" in text and key not in text
        return delegate("outbox", query="验收")

    commands.extend([delegate("search", query="验收"), status, answer])
    reply = await chat.send("帮我查验收和发件记录")
    assert reply["frontdesk"] == "answer"
    assert chat.history()[-1]["mail_sources"] == [
        dict(id=key, origin="mailbox", number=1, subject="验收")
    ]
    assert not chat.mailbox.original.called

    def resume(text):
        assert "previous_sources" in text and key not in text
        return delegate("mail_plan", numbers=[1], objectives=["task"])

    commands.extend([resume, delegate("mail_plan", objectives=["task"])])

    async def model(*args, **kwargs):
        return dict(
            answer="建议核对",
            steps=[
                dict(
                    kind="task", number=1, quote="17号", project="验收", text="跟进验收"
                )
            ],
        )

    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    reply = await chat.send("按第一封建待办")
    chat.mailbox.original.assert_awaited_once_with(key)
    assert reply["messages"][-1]["steps"][0]["kind"] == "task"
    assert not chat.projects.tracker.current()[1] and not commands


@pytest.mark.parametrize(
    "number,quote,expected",
    [(2, "12月19号", ["task"]), (2, "错误引文", []), (1, "17号", [])],
)
async def test_followup_uses_corrected_date_from_second_search_only(
    desk, monkeypatch, number, quote, expected
):
    chat, commands, first = desk
    account = chat.mailbox.account
    ref = ("INBOX", "23", 2)
    second = mail_key(account, ref)
    chat.mailbox.rows.append(
        dict(
            id=second,
            subject="更正交期",
            date="2026-12-17",
            address="demo@example.test",
        )
    )
    chat.mailbox.sources[second] = ref
    chat.service.store.cache(
        _parsed_cache_key(cache_identity(account), *ref),
        dict(
            subject="更正交期", body_text="改为12月19号确认", issues=[], attachments=[]
        ),
    )

    def more(text):
        assert "2026-12-16" in text and "17号" in text
        return delegate("search", query="更正交期")

    def dates(text):
        assert "2026-12-17" in text and "12月19号" in text
        ids = list(dict.fromkeys(re.findall(r"fdread_[a-f0-9]{64}", text)))
        assert len(ids) == 2
        return dict(
            mode="answer",
            message="验收要求17号确认。[1] 交期更正为19号。[2]",
            response_basis=dict(kind="observations", observation_ids=ids),
        )

    commands.extend([delegate("search", query="验收"), more, dates])
    reply = await chat.send("分别查验收和更正交期的确认日期，先不要拟回复。")
    assert reply["frontdesk"] == "answer" and not commands
    links = chat.history()[-1]["mail_sources"]
    assert [(s["id"], s["number"]) for s in links] == [(first, 1), (second, 2)]
    assert not chat.mailbox.original.called

    async def model(*args, payload, **kwargs):
        assert [row["body"] for row in payload["mail"]] == ["改为12月19号确认"]
        step = dict(kind="task", number=1, quote=quote, project="验收", text="核实交期")
        return dict(answer="核对交期", steps=[step])

    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    commands.extend(
        [
            delegate("mail_plan", numbers=[number], objectives=["task"]),
            delegate("mail_plan", objectives=["task"]),
        ]
    )
    result = await chat.send("改成只按第二封建待办，不要拟回复。")
    if number == 2:
        chat.mailbox.original.assert_awaited_once_with(second)
    else:
        assert result["frontdesk"] == "clarify" and not chat.mailbox.original.called
    steps = result["messages"][-1].get("steps", [])
    assert [s["kind"] for s in steps] == expected
    assert not chat.mail.outbox.list() and not chat.projects.tracker.current()[1]


@pytest.mark.parametrize("goals", [[], ["task"]])
async def test_compact_catalog_only_exposes_pre_read_goals(desk, goals):
    chat, commands, _ = desk
    shown = []

    def inspect(next_command):
        def respond(text):
            data = json.loads(text)
            shown.append({c["capability_id"] for c in data["candidate_capabilities"]})
            return next_command(text) if callable(next_command) else next_command

        return respond

    commands.extend(
        [
            inspect(delegate("search", query="验收", objectives=goals)),
            inspect(delegate("outbox", query="验收")),
            inspect(answer),
        ]
    )
    response = await chat.send("查验收和发件记录" + ("，再建待办" if goals else ""))
    reads = {
        "mailhub.search",
        "mailhub.original",
        "mailhub.outbox",
        "mailhub.project",
        "mailhub.response",
    }
    allowed = reads | ({"mailhub.mail_plan"} if goals else set())
    from agentctl.embed.task_assist import TaskAssist

    if "accept_goals" in TaskAssist.__dataclass_fields__:
        assert shown[0] == reads | {"mailhub." + k for k in frontdesk.TOOLS}
    else:
        assert len(shown[0]) == 12 and reads <= shown[0]
    assert shown[1:] == [allowed, allowed]
    assert response["frontdesk"] == ("clarify" if goals else "answer") and not commands
    assert not chat.mail.outbox.list() and not chat.projects.tracker.current()[1]


async def test_discovery_cannot_expand_authority_after_read(desk):
    chat, commands, _ = desk
    exposed = []

    def observe(text):
        data = json.loads(text)
        exposed.extend(
            item["capability_id"]
            for key in ("candidate_capabilities", "described_capabilities")
            for item in data.get(key, [])
        )
        return answer(text)

    commands.extend(
        [
            delegate("search", query="验收"),
            {"capability_search_query": "修改项目优先级置顶"},
            observe,
            observe,
        ]
    )
    response = await chat.send("查验收，不修改任何记录")
    assert response["frontdesk"] in {"blocked", "answer"}
    assert set(exposed) <= {
        "mailhub.search",
        "mailhub.original",
        "mailhub.project",
        "mailhub.outbox",
        "mailhub.response",
    }
    assert not chat.mail.outbox.list() and not chat.projects.tracker.current()[1]


@pytest.mark.parametrize("follow", ["memory", "mail", "mail_plan"])
async def test_evidence_does_not_authorize_changes(desk, follow):
    chat, commands, _ = desk
    commands.extend(
        [
            delegate("search", query="验收"),
            delegate(follow, numbers=[1], objectives=["reply"]),
        ]
    )
    reply = await chat.send("查一下验收，不要操作")
    assert reply["frontdesk"] in ("blocked", "clarify")
    assert not chat.mailbox.original.called and not chat.mail.outbox.list()
    assert not chat.personal.state()["items"]


async def test_repeated_lookup_repairs_once_without_reread(desk, monkeypatch):
    chat, commands, _ = desk
    call = delegate("search", query="验收")
    commands.extend([call, call, answer])
    original = chat.service.store.cached
    calls = []

    def cached(k):
        calls.append(k)
        return original(k)

    monkeypatch.setattr(chat.service.store, "cached", cached)
    reply = await chat.send("查验收")
    assert len(calls) == 1 and reply["frontdesk"] == "answer"


async def test_malformed_mode_is_replanned_before_execution(desk):
    chat, commands, _ = desk
    commands.extend(
        [
            {**delegate("mail"), "mode": "delegation"},
            delegate("search", query="验收"),
            answer,
        ]
    )
    reply = await chat.send("查验收")
    assert reply["frontdesk"] == "answer" and not chat.mail.outbox.list()


async def test_original_goals_checked_independently(desk):
    chat, commands, _ = desk
    commands.extend(
        [
            delegate("search", query="验收", objectives=["task"]),
            delegate("mail_plan", numbers=[1]),
            delegate("mail", objectives=["forward"]),
        ]
    )
    reply = await chat.send("查验收并加一项待办")
    assert "不一致" in reply["messages"][-1]["content"]
    assert not chat.mailbox.original.called and not chat.mail.outbox.list()


async def test_invalid_answer_basis_is_never_published(desk):
    chat, commands, _ = desk
    invalid = dict(
        mode="answer",
        message="已查到不可靠的内容",
        response_basis=dict(kind="observations", observation_ids=["unknown"]),
    )
    commands.extend([delegate("search", query="验收"), invalid, invalid])
    reply = await chat.send("查验收")
    assert reply["frontdesk"] == "blocked" and "不可靠" not in str(chat.history())


async def test_memory_and_read_separate_their_inputs_and_receipts(desk, monkeypatch):
    chat, commands, key = desk
    remember = AsyncMock(return_value="已记录偏好。")
    monkeypatch.setattr(chat.personal, "remember", remember)

    def query(text):
        assert "mailhub.memory" not in text and "mailhub.mail" not in text
        return delegate("search", query="验收")

    commands.extend([delegate("memory", lookup="查验收邮件"), query, answer])
    reply = await chat.send("记住我偏好简短回复，再查验收邮件。")
    remember.assert_awaited_once()
    response = reply["messages"][-1]
    assert "已记录偏好" in response["content"] and "17号" in response["content"]
    assert response["mail_sources"][0]["id"] == key


async def test_account_switch_invalidates_the_pending_read(desk):
    from local_host.resume_screening import ScreeningError

    chat, commands, _ = desk

    def query(text):
        store = chat.service.store
        store.set_config(
            "account", {**store.config("account"), "credential_ref": "changed"}
        )
        return delegate("search", query="验收")

    commands.append(query)
    with pytest.raises(ScreeningError, match="mail_selection_changed"):
        await chat.send("查验收")
    assert not chat.mailbox.original.called and not chat.history()
