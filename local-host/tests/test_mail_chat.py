"""No-network coverage of conversational mail operations."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from local_host import mail_chat as mail_chat_module
from local_host.mail_chat import WorkspaceMailChat
from local_host.screening_routes import ChatContext


class FakeStore:
    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}

    def job(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)


class FakeService:
    def __init__(self) -> None:
        self.store = FakeStore()

    def model_settings(self, purpose="") -> object:
        return object()


class FakeOutbox:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.draft_calls: list[dict[str, Any]] = []
        self.forward_calls: list[dict[str, Any]] = []
        self.send_calls: list[tuple[str, int]] = []
        self.error: Exception | None = None

    def list(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self.records]

    def get(self, record_id: str) -> dict[str, Any]:
        for record in self.records:
            if record["id"] == record_id:
                return dict(record)
        raise MailError("mail_outbox_record_not_found")

    async def draft(
        self, *, to: list[str], subject: str, body_text: str
    ) -> dict[str, Any]:
        if self.error:
            raise self.error
        self.draft_calls.append(
            {"to": list(to), "subject": subject, "body_text": body_text}
        )
        record = {
            "id": f"outbox-{len(self.records) + 1}",
            "kind": "compose",
            "status": "draft",
            "revision": 1,
            "sender": "workspace@example.test",
            "to": list(to),
            "subject": subject,
            "body_text": body_text,
            "source_job_id": None,
            "source_result_ids": [],
            "items": [],
        }
        self.records.insert(0, record)
        return dict(record)

    async def forward(
        self,
        *,
        to: list[str],
        job_id: str,
        result_ids: list[str],
        body_text: str = "",
    ) -> dict[str, Any]:
        self.forward_calls.append(
            {
                "to": list(to),
                "job_id": job_id,
                "result_ids": list(result_ids),
                "body_text": body_text,
            }
        )
        record = {
            "id": f"outbox-{len(self.records) + 1}",
            "kind": "forward",
            "status": "draft",
            "revision": 1,
            "sender": "workspace@example.test",
            "to": list(to),
            "subject": "转发邮件",
            "body_text": body_text,
            "source_job_id": job_id,
            "source_result_ids": list(result_ids),
            "items": [],
        }
        self.records.insert(0, record)
        return dict(record)

    def update(
        self,
        record_id: str,
        revision: int,
        to: list[str],
        subject: str,
        body_text: str,
    ) -> dict[str, Any]:
        for record in self.records:
            if record["id"] == record_id:
                assert record["revision"] == revision
                record.update(
                    to=list(to),
                    subject=subject,
                    body_text=body_text,
                    revision=revision + 1,
                )
                return dict(record)
        raise MailError("mail_outbox_record_not_found")

    async def send(self, record_id: str, revision: int) -> dict[str, Any]:
        if self.error:
            raise self.error
        self.send_calls.append((record_id, revision))
        for record in self.records:
            if record["id"] == record_id:
                assert record["revision"] == revision
                record["status"] = "sending"
                return dict(record)
        raise MailError("mail_outbox_record_not_found")


class MailError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _output(
    *,
    subject: str = "项目沟通",
    body_text: str = "您好，想与您沟通项目安排。",
    to: list[str] | None = None,
    action: str = "draft",
) -> dict[str, Any]:
    return {
        "action": action,
        "to": to or [],
        "subject": subject,
        "body_text": body_text,
        "group": "",
        "names": [],
    }


def _install_model(
    monkeypatch: pytest.MonkeyPatch,
    output: dict[str, Any] | Exception,
    *,
    payloads: list[dict[str, Any]] | None = None,
) -> None:
    async def fake_call(
        _settings: object,
        *,
        system_prompt: str,
        payload: dict[str, Any],
        max_tokens: int,
    ) -> dict[str, Any]:
        assert "不得推断或新增收件地址" in system_prompt
        assert max_tokens == 1_200
        assert len(json.dumps(payload, ensure_ascii=False)) <= 24_000
        if payloads is not None:
            payloads.append(payload)
        if isinstance(output, Exception):
            raise output
        return output

    monkeypatch.setattr(mail_chat_module, "call_structured_model", fake_call)


def _history(message: str) -> list[dict[str, Any]]:
    return [{"role": "user", "content": message}]


def _chat() -> tuple[WorkspaceMailChat, FakeService, FakeOutbox]:
    service = FakeService()
    outbox = FakeOutbox()
    return WorkspaceMailChat(service, outbox), service, outbox


@pytest.mark.asyncio
async def test_writing_saves_a_draft_without_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    _install_model(monkeypatch, _output())

    result = await chat.handle(
        "帮我写一封邮件，表达想约时间聊项目安排",
        _history("帮我写一封邮件，表达想约时间聊项目安排"),
    )

    assert result is not None
    assert result["view"] == "outbox"
    assert result["outbox"]["status"] == "draft"
    assert result["outbox"]["to"] == []
    assert "补充收件邮箱" in result["reply"]
    assert outbox.draft_calls[0]["body_text"] == "您好，想与您沟通项目安排。"
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_explicit_write_and_send_requires_review_of_generated_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    _install_model(monkeypatch, _output())

    result = await chat.handle(
        "帮我写并发送给 alice@example.test，说明想约时间聊项目安排",
        _history("帮我写并发送给 alice@example.test，说明想约时间聊项目安排"),
    )

    assert result is not None
    assert outbox.draft_calls[0]["to"] == ["alice@example.test"]
    assert outbox.send_calls == []
    assert result["outbox"]["status"] == "draft"
    assert "尚未发送" in result["reply"]


@pytest.mark.asyncio
async def test_send_without_recipient_asks_without_creating_a_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    result = await chat.handle(
        "发送邮件给招聘经理，介绍一下这个岗位",
        _history("发送邮件给招聘经理，介绍一下这个岗位"),
    )

    assert result is not None
    assert "提供收件邮箱" in result["reply"]
    assert outbox.draft_calls == []
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_editing_a_selected_draft_requires_confirmation_of_updated_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    outbox.records.append(
        {
            "id": "draft-1",
            "kind": "compose",
            "status": "draft",
            "revision": 4,
            "sender": "workspace@example.test",
            "to": ["alice@example.test"],
            "subject": "较长的主题",
            "body_text": "原始正文，需要精简。",
            "source_job_id": None,
            "source_result_ids": [],
            "items": [],
        }
    )
    _install_model(
        monkeypatch,
        _output(subject="项目沟通", body_text="您好，想聊项目安排。"),
    )

    message = "把草稿改得简洁些，然后发送这封邮件"
    result = await chat.handle(
        message,
        _history(message),
        last_outbox_id="draft-1",
    )

    assert result is not None
    assert outbox.records[0]["subject"] == "项目沟通"
    assert outbox.records[0]["body_text"] == "您好，想聊项目安排。"
    assert outbox.records[0]["revision"] == 5
    assert outbox.send_calls == []
    assert result["outbox"]["status"] == "draft"
    result = await chat.handle(
        "请确认发送。",
        _history("请确认发送。"),
        context={"outbox_id": "draft-1", "outbox_revision": 5},
    )
    assert result is not None
    assert outbox.send_calls == [("draft-1", 5)]
    assert result["outbox"]["status"] == "sending"


@pytest.mark.asyncio
async def test_negative_send_instruction_saves_only_a_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    _install_model(monkeypatch, _output())

    message = "帮我写一封邮件给 alice@example.test，先不要发送"
    result = await chat.handle(message, _history(message))

    assert result is not None
    assert result["outbox"]["status"] == "draft"
    assert result["outbox"]["to"] == ["alice@example.test"]
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_ambiguous_forward_source_is_not_guessed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, service, outbox = _chat()
    job = {
        "id": "job-1",
        "status": "completed",
        "account_email": "workspace@example.test",
        "results": [
            {
                "id": "result-1",
                "name": "林晓",
                "group": "优先沟通",
                "source": {"subject": "成本会计岗位沟通"},
            }
        ],
    }
    service.store.jobs["job-1"] = job

    message = "转发这些到 alice@example.test"
    result = await chat.handle(
        message,
        _history(message),
        context={"job_id": "job-1"},
        current_job=job,
    )

    assert result is not None
    assert "指定当前筛选结果" in result["reply"]
    assert outbox.forward_calls == []
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_model_cannot_invent_a_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    _install_model(
        monkeypatch,
        _output(to=["invented@example.test"]),
    )

    message = "帮我写一封邮件，内容是问候对方"
    result = await chat.handle(message, _history(message))

    assert result is not None
    assert "无法从本条消息确认" in result["reply"]
    assert outbox.draft_calls == []
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_repeat_send_does_not_resend_an_already_sent_record() -> None:
    chat, _, outbox = _chat()
    outbox.records.append(
        {
            "id": "sent-1",
            "kind": "compose",
            "status": "sent",
            "revision": 2,
            "sender": "workspace@example.test",
            "to": ["alice@example.test"],
            "subject": "项目沟通",
            "body_text": "您好。",
            "source_job_id": None,
            "source_result_ids": [],
            "items": [],
        }
    )

    result = await chat.handle(
        "再次发送",
        _history("再次发送"),
        last_outbox_id="sent-1",
    )

    assert result is not None
    assert "不会自动重复发送" in result["reply"]
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_gateway_failure_never_creates_or_sends_mail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()

    class GatewayFailure(RuntimeError):
        code = "model_gateway_timeout"

    _install_model(monkeypatch, GatewayFailure("timeout"))
    message = "写一封邮件，问候对方并约时间沟通"
    result = await chat.handle(message, _history(message))

    assert result is not None
    assert "响应超时" in result["reply"]
    assert outbox.draft_calls == []
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_screening_commands_fall_through_to_screening_chat() -> None:
    chat, _, _ = _chat()

    result = await chat.handle(
        "继续筛选浦东的成本会计简历",
        _history("继续筛选浦东的成本会计简历"),
    )

    assert result is None


@pytest.mark.asyncio
async def test_forward_uses_a_referenced_saved_group_or_subject_only() -> None:
    chat, service, outbox = _chat()
    job = {
        "id": "job-2",
        "status": "completed",
        "account_email": "workspace@example.test",
        "results": [
            {
                "id": "result-1",
                "name": "林晓",
                "group": "优先沟通",
                "source": {"subject": "成本会计岗位沟通"},
            },
            {
                "id": "result-2",
                "name": "王敏",
                "group": "薪资需要协商",
                "source": {"subject": "薪资安排"},
            },
        ],
    }
    service.store.jobs["job-2"] = job

    message = "转发主题包含薪资的邮件给 alice@example.test"
    result = await chat.handle(
        message,
        _history(message),
        context={"job_id": "job-2"},
        current_job=job,
    )

    assert result is not None
    assert outbox.forward_calls == [
        {
            "to": ["alice@example.test"],
            "job_id": "job-2",
            "result_ids": ["result-2"],
            "body_text": "",
        }
    ]
    assert outbox.send_calls == []
    assert result["outbox"]["status"] == "draft"
    assert "尚未发送" in result["reply"]
    followup = await chat.handle(
        "发送草稿",
        _history("发送草稿"),
        context={"outbox_id": result["outbox_id"], "outbox_revision": 1},
    )
    assert followup is not None
    assert "右侧核对" in followup["reply"]
    assert outbox.send_calls == []


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("，不要发给 b@example.test", []),
        (" 或者 b@example.test", []),
        ("，b@invalid", []),
        ("，先不发", ["a@example.test"]),
        (
            "、b@example.test 以及 c@example.test",
            ["a@example.test", "b@example.test", "c@example.test"],
        ),
    ],
)
@pytest.mark.asyncio
async def test_screening_forward_only_drafts_a_single_recipient_list(
    suffix: str, expected: list[str]
) -> None:
    chat, service, outbox = _chat()
    service.store.jobs["job"] = {
        "id": "job",
        "results": [{"id": "one", "name": "林晓"}],
    }
    message = "转发林晓的邮件给 a@example.test" + suffix
    result = await chat.handle(message, _history(message), context={"job_id": "job"})
    assert result is not None
    assert outbox.send_calls == []
    if expected:
        assert result["outbox"]["to"] == expected
        assert result["outbox"]["status"] == "draft"
    else:
        assert outbox.forward_calls == []
        assert "列在一起" in result["reply"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "发送草稿，先不发",
        "确认发送吗？",
        "如果明天收到回复就发出去",
        "别发送这封邮件",
        "“发送草稿”是什么意思？",
        "发送这封邮件给 other@example.test",
    ],
)
async def test_only_standalone_commands_can_send_selected_draft(message: str) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["first@example.test"], subject="主题", body_text="正文"
    )
    result = await chat.handle(
        message,
        _history(message),
        context={"outbox_id": draft["id"], "outbox_revision": draft["revision"]},
    )
    assert result is not None
    assert outbox.get(draft["id"]) == draft
    assert outbox.send_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["cc", "bcc"])
async def test_copy_addresses_require_panel_review_and_are_not_model_input(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(to=["to@example.test"], subject="主题", body_text="正文")
    outbox.records[0][role] = ["hidden@example.test"]
    payloads: list[dict[str, Any]] = []
    _install_model(monkeypatch, _output(), payloads=payloads)
    result = await chat.handle(
        "润色正文", _history("密送 hidden@example.test"), last_outbox_id=draft["id"]
    )
    assert result and "核对" in result["reply"]
    assert len(payloads) == 1 and "hidden@example.test" not in str(payloads)
    result = await chat.handle(
        "发送草稿",
        [],
        context={
            "outbox_id": draft["id"],
            "outbox_revision": result["outbox"]["revision"],
        },
    )
    assert result and "右侧核对" in result["reply"]
    assert not outbox.send_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role",
    [
        "抄送给",
        "密送给",
        "密件抄送给",
        "秘密抄送给",
        "暗抄送给",
        "暗送给",
        "CC:",
        "BCC 给",
    ],
)
async def test_copy_requests_never_become_public_recipients(role: str) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(to=["to@example.test"], subject="主题", body_text="正文")
    message = f"转发给 a@example.test，{role} hidden@example.test"
    assert chat._recipient_addresses(message) == []
    assert chat._recipient_addresses(f"转发并{role} hidden@example.test") == []
    result = await chat.handle(message, [], last_outbox_id=draft["id"])
    assert result and "右侧" in result["reply"]
    assert result["outbox"] == draft
    assert not outbox.send_calls and not outbox.forward_calls


@pytest.mark.parametrize(
    "role", ["密送给", "密件抄送给", "秘密抄送给", "暗抄送给", "暗送给", "BCC 给"]
)
def test_blind_copy_aliases_are_hidden_from_history(role: str) -> None:
    assert mail_chat_module.contains_blind_address(f"{role} hidden@example.test")
    assert not mail_chat_module.contains_blind_address("发给 bcc@example.test")
    assert not mail_chat_module.contains_blind_address("抄送给 visible@example.test")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected_to", "content", "expected_body"),
    [
        (
            "不要把收件人改为 b@example.test，只把正文改成价格待定",
            ["a@example.test"],
            "只把正文改成价格待定",
            "价格待定",
        ),
        (
            "把收件人改为 b@example.test，并删掉价格",
            ["b@example.test"],
            "删掉价格",
            "请确认。",
        ),
        (
            "请将收件地址换成 b@example.test、c@example.test并删除价格",
            ["b@example.test", "c@example.test"],
            "删除价格",
            "请确认。",
        ),
    ],
)
async def test_recipient_and_body_edits_share_one_revision(
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    expected_to: list[str],
    content: str,
    expected_body: str,
) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["a@example.test"], subject="原主题", body_text="价格 100 元，请确认。"
    )
    payloads: list[dict[str, Any]] = []
    _install_model(monkeypatch, _output(body_text=expected_body), payloads=payloads)
    result = await chat.handle(message, _history(message), last_outbox_id=draft["id"])
    assert result and result["outbox"] == {
        **draft,
        "to": expected_to,
        "body_text": expected_body,
        "revision": 2,
    }
    assert payloads[0]["request"] == content
    assert payloads[0]["selected_draft"]["to"] == expected_to
    assert payloads[0]["recent_chat"] == []
    assert not outbox.send_calls


@pytest.mark.asyncio
async def test_recipient_and_subject_change_preserves_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["a@example.test"], subject="原主题", body_text="原正文"
    )
    _install_model(monkeypatch, _output(subject="会议安排"))
    result = await chat.handle(
        "把收件人改为 b@example.test，主题改为会议安排", [], last_outbox_id=draft["id"]
    )
    assert result and result["outbox"] == {
        **draft,
        "to": ["b@example.test"],
        "subject": "会议安排",
        "revision": 2,
    }
    assert "收件人和内容已修改" in result["reply"]
    assert not outbox.send_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        _output(action="clarify"),
        _output(body_text="价格 100 元，请确认。"),
        _output(body_text=""),
        _output(to=["other@example.test"]),
        MailError("model_gateway_timeout"),
    ],
)
async def test_failed_content_change_does_not_save_new_recipient(
    monkeypatch: pytest.MonkeyPatch, output: dict[str, Any] | Exception
) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["a@example.test"], subject="原主题", body_text="价格 100 元，请确认。"
    )
    _install_model(monkeypatch, output)
    result = await chat.handle(
        "把收件人改为 b@example.test，删除价格", [], last_outbox_id=draft["id"]
    )
    assert result and result["outbox"] == draft
    assert outbox.get(draft["id"]) == draft
    assert not outbox.send_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "不要把收件人改为 b@example.test",
        "收件人不要改为 b@example.test",
        "如果同意就把收件人改为 b@example.test",
        "“把收件人改为 b@example.test”是什么意思？",
        "把收件人改为 b@example.test 吗？",
        "把收件人改为 b@example.test，如果需要改正文",
        "把收件人改为 b@example.test，不对，只改正文",
        "把收件人改为 b@example.test，并",
        "把收件人改为 .b@example.test",
        "把收件人改为 b@example.test 或者 c@example.test",
        "把收件人改为同事，正文改为 b@example.test",
        "把收件人改为 b@example.test，收件人改为 c@example.test",
    ],
)
async def test_negated_or_unclear_recipient_change_leaves_draft_intact(
    monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(to=["a@example.test"], subject="主题", body_text="正文")
    payloads: list[dict[str, Any]] = []
    _install_model(monkeypatch, _output(), payloads=payloads)
    result = await chat.handle(message, [], last_outbox_id=draft["id"])
    assert result and result["outbox"] == draft
    assert outbox.get(draft["id"]) == draft
    assert not outbox.send_calls and not payloads


@pytest.mark.asyncio
async def test_changing_recipients_and_requesting_send_only_updates_draft() -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["first@example.test"], subject="主题", body_text="正文"
    )
    message = "把收件人改为 second@example.test，然后发送草稿"
    result = await chat.handle(message, _history(message), last_outbox_id=draft["id"])
    assert result is not None
    assert result["outbox"]["to"] == ["second@example.test"]
    assert result["outbox"]["status"] == "draft"
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_new_email_subject_and_body_are_not_misread_as_draft_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    _install_model(
        monkeypatch, _output(subject="会议时间确认", body_text="您好，想确认会议时间。")
    )

    message = "帮我写一封给 alice@example.test 的邮件，主题是会议时间确认，正文询问对方是否方便"
    result = await chat.handle(message, _history(message))

    assert result is not None
    assert result["outbox"]["status"] == "draft"
    assert result["outbox"]["to"] == ["alice@example.test"]
    assert outbox.send_calls == []


@pytest.mark.asyncio
async def test_send_draft_phrase_is_not_treated_as_a_negative_instruction() -> None:
    chat, _, outbox = _chat()
    outbox.records.append(
        {
            "id": "draft-2",
            "kind": "compose",
            "status": "draft",
            "revision": 1,
            "sender": "workspace@example.test",
            "to": ["alice@example.test"],
            "subject": "项目沟通",
            "body_text": "您好。",
            "source_job_id": None,
            "source_result_ids": [],
            "items": [],
        }
    )

    result = await chat.handle(
        "发送草稿",
        _history("发送草稿"),
        context={"outbox_id": "draft-2", "outbox_revision": 1, "view": "outbox"},
        last_outbox_id="unrelated",
    )

    assert result is not None
    assert outbox.send_calls == [("draft-2", 1)]


@pytest.mark.parametrize("revision", [True, "1", 1.0, 0, -1])
def test_chat_version_must_be_a_positive_integer(revision: Any) -> None:
    with pytest.raises(ValidationError):
        ChatContext(outbox_id="draft", outbox_revision=revision)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        {},
        {"outbox_revision": 1},
        {"outbox_id": "outbox-1"},
        {"outbox_id": "outbox-1", "outbox_revision": True},
        {"outbox_id": "outbox-1", "outbox_revision": 1, "view": "mailbox"},
        {"outbox_id": "outbox-1", "outbox_revision": 1, "job_id": "unrelated"},
    ],
)
async def test_chat_never_authorizes_delivery_from_history_or_ambiguous_selection(
    context: dict[str, Any],
) -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["one@example.test"], subject="主题", body_text="正文"
    )
    result = await chat.handle(
        "确认发送", [], context=context, last_outbox_id=draft["id"]
    )
    assert result and "没有发送" in result["reply"] and "右侧核对" in result["reply"]
    assert not outbox.send_calls


@pytest.mark.asyncio
async def test_chat_cannot_send_or_edit_an_unseen_revision_or_retry_failure() -> None:
    chat, _, outbox = _chat()
    draft = await outbox.draft(
        to=["one@example.test"], subject="主题", body_text="正文"
    )
    context = ChatContext(
        outbox_id=draft["id"], outbox_revision=draft["revision"], view="outbox"
    ).model_dump(exclude_none=True)
    newer = outbox.update(draft["id"], 1, ["two@example.test"], "主题", "更新")
    for message in ("确认发送", "把收件人改为 third@example.test"):
        result = await chat.handle(message, [], context=context)
        assert result and "刷新" in result["reply"]
        assert outbox.get(draft["id"]) == newer
    status = await chat.handle("查看当前邮件的发送情况", [], context=context)
    assert status and status["outbox"] == newer
    context["outbox_revision"] = newer["revision"]
    outbox.records[0]["requires_review"] = True
    result = await chat.handle("发送草稿", [], context=context)
    assert result and "右侧核对新的收件人" in result["reply"]
    outbox.records[0]["requires_review"] = False
    outbox.records[0]["status"] = "failed"
    result = await chat.handle("发送草稿", [], context=context)
    assert result and "重试" in result["reply"]
    assert not outbox.send_calls


@pytest.mark.asyncio
async def test_writing_about_sent_resume_mail_does_not_open_outbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat, _, outbox = _chat()
    _install_model(
        monkeypatch, _output(subject="简历已收到", body_text="您好，简历已收到，谢谢。")
    )

    message = "帮我写一封邮件告诉对方简历已发送"
    result = await chat.handle(message, _history(message))

    assert result is not None
    assert result["outbox"]["status"] == "draft"
    assert outbox.send_calls == []
