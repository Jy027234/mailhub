"""No-network coverage of conversational mail operations."""

from __future__ import annotations

import json
from typing import Any

import pytest

from local_host import mail_chat as mail_chat_module
from local_host.mail_chat import WorkspaceMailChat


class FakeStore:
    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}

    def job(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)


class FakeService:
    def __init__(self) -> None:
        self.store = FakeStore()

    def model_settings(self) -> object:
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
async def test_explicit_write_and_send_sends_only_after_draft_creation(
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
    assert outbox.send_calls == [("outbox-1", 1)]
    assert result["outbox"]["status"] == "sending"
    assert "正在处理" in result["reply"]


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
async def test_editing_a_selected_draft_then_sends_updated_revision(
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
    assert outbox.send_calls == [("outbox-1", 1)]
    assert result["outbox"]["status"] == "sending"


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
        "发送草稿", _history("发送草稿"), last_outbox_id="draft-2"
    )

    assert result is not None
    assert outbox.send_calls == [("draft-2", 1)]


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
