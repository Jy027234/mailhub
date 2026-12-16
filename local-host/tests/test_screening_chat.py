"""No-network tests for the persisted resume-screening conversation."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from local_host import screening_chat as screening_chat_module
from local_host.screening_chat import ScreeningChat, ScreeningChatError


class MemoryStore:
    def __init__(self) -> None:
        self.configs: dict[str, dict[str, Any]] = {
            "account": {
                "email_address": "screening@example.test",
                "folders": [{"name": "INBOX", "folder_ref": "imap-folder-inbox"}],
            }
        }
        self.job_records: dict[str, dict[str, Any]] = {}

    def config(self, key: str) -> dict[str, Any] | None:
        return self.configs.get(key)

    def set_config(self, key: str, value: dict[str, Any]) -> None:
        self.configs[key] = value

    def job(self, job_id: str) -> dict[str, Any] | None:
        return self.job_records.get(job_id)

    def jobs(self) -> list[dict[str, Any]]:
        return sorted(
            self.job_records.values(),
            key=lambda job: str(job.get("created_at", "")),
            reverse=True,
        )


class FakeService:
    def __init__(self) -> None:
        self.store = MemoryStore()
        self.active_job_id: str | None = None
        self.started: list[Any] = []
        self.start_error: Exception | None = None

    def model_settings(self, purpose="") -> object:
        return object()

    def active_id(self) -> str | None:
        return self.active_job_id

    async def start(self, criteria: Any) -> dict[str, Any]:
        if self.start_error:
            raise self.start_error
        self.started.append(criteria)
        job_id = f"job-{len(self.started)}"
        job = {
            "id": job_id,
            "status": "queued",
            "created_at": "2026-11-15T00:00:00+00:00",
            "criteria": criteria.model_dump(),
            "progress": {
                "stage": "等待扫描",
                "scanned": 0,
                "total": 0,
                "processed": 0,
                "candidates": 0,
            },
            "coverage": [],
            "results": [],
            "error_code": None,
            "model": "test-model",
        }
        self.store.job_records[job_id] = job
        return job


def _output(
    action: str,
    criteria: dict[str, Any] | None = None,
    reply: str = "筛选条件已整理。",
) -> dict[str, Any]:
    return {
        "action": action,
        "criteria": criteria or {},
        "reply": reply,
    }


def _install_model(
    monkeypatch: pytest.MonkeyPatch,
    outputs: list[dict[str, Any]],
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
        assert "start" in system_prompt
        assert max_tokens == 900
        if payloads is not None:
            payloads.append(payload)
        return outputs.pop(0)

    monkeypatch.setattr(screening_chat_module, "call_structured_model", fake_call)


@pytest.mark.asyncio
async def test_start_and_followup_change_reuse_prior_criteria(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    payloads: list[dict[str, Any]] = []
    _install_model(
        monkeypatch,
        [
            _output(
                "start",
                {
                    "residence": "上海浦东新区",
                    "salary_min": 7000,
                    "salary_max": 9000,
                    "skill": "成本核算",
                    "folders": ["INBOX"],
                },
            ),
            _output("start", {"salary_min": 8000, "salary_max": 10000}),
        ],
        payloads=payloads,
    )

    first = await chat.send("筛选浦东的成本核算会计，月薪7000到9000")
    second = await chat.send("把月薪改成8000到10000，继续筛选")

    assert first["job"]["id"] == "job-1"
    assert second["job"]["id"] == "job-2"
    assert service.started[0].folders == ["imap-folder-inbox"]
    assert service.started[1].residence == "上海浦东新区"
    assert service.started[1].salary_min == 8000
    assert service.started[1].salary_max == 10000
    assert service.started[1].folders == ["imap-folder-inbox"]
    assert payloads[0]["previous_criteria"]["folders"] == ["imap-folder-inbox"]
    assert payloads[1]["previous_criteria"]["salary_min"] == 7000
    assert payloads[1]["available_folders"] == [
        {"name": "INBOX", "folder_ref": "imap-folder-inbox"}
    ]
    assert len(payloads[1]["messages"]) == 3
    assert len(chat.history()) == 4
    first_reply = first["messages"][-1]["content"]
    assert "收件箱" in first_reply
    assert "imap-folder-inbox" not in first_reply
    assert "job-1" not in first_reply


@pytest.mark.asyncio
async def test_clarification_is_persisted_without_starting_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    _install_model(
        monkeypatch,
        [_output("clarify", {"residence": "上海浦东新区"}, "请补充月薪范围。")],
    )

    result = await chat.send("帮我找浦东的成本会计")

    assert service.started == []
    assert result["job"] is None
    assert result["messages"][-1]["role"] == "assistant"
    assert "尚未启动筛选" in result["messages"][-1]["content"]
    persisted = service.store.configs["resume_screening_chat"]
    assert [item["role"] for item in persisted["messages"]] == ["user", "assistant"]
    assert persisted["last_criteria"]["residence"] == "上海浦东新区"


@pytest.mark.asyncio
async def test_active_job_reports_real_progress_and_blocks_second_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    active_job = {
        "id": "active-123",
        "status": "running",
        "progress": {
            "stage": "分析简历",
            "scanned": 20,
            "total": 20,
            "processed": 7,
            "candidates": 9,
        },
        "results": [
            {
                "name": "Private Candidate Name",
                "salary_evidence": "Private candidate evidence",
                "source": {"subject": "Private mail subject"},
                "group": "优先沟通",
            }
        ],
    }
    service.active_job_id = "active-123"
    service.store.job_records["active-123"] = active_job
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    payloads: list[dict[str, Any]] = []
    _install_model(
        monkeypatch,
        [
            _output(
                "start",
                {
                    "residence": "上海浦东新区",
                    "salary_min": 7000,
                    "salary_max": 9000,
                    "skill": "成本核算",
                    "folders": ["imap-folder-inbox"],
                },
            )
        ],
        payloads=payloads,
    )

    result = await chat.send("继续筛选")

    assert service.started == []
    assert result["job"] == active_job
    reply = result["messages"][-1]["content"]
    assert "正在进行" in reply
    assert "已扫描 20 封" in reply
    assert "发现候选 9 份" in reply
    assert "已分析 7/9 份" in reply
    assert "active-123" not in reply
    assert "running" not in reply
    serialized_payload = json.dumps(payloads[0], ensure_ascii=False)
    assert "Private Candidate Name" not in serialized_payload
    assert "Private candidate evidence" not in serialized_payload
    assert "Private mail subject" not in serialized_payload
    assert payloads[0]["current_job"]["groups"] == {"优先沟通": 1}
    assert "id" not in payloads[0]["current_job"]


@pytest.mark.asyncio
async def test_protected_criteria_key_is_rejected_without_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    _install_model(
        monkeypatch,
        [
            _output(
                "start",
                {
                    "residence": "上海浦东新区",
                    "salary_min": 7000,
                    "salary_max": 9000,
                    "skill": "成本核算",
                    "folders": ["INBOX"],
                    "age": 30,
                },
            )
        ],
    )

    result = await chat.send("筛选浦东成本会计，并按年龄筛选")

    assert service.started == []
    assert result["job"] is None
    assert "不会按年龄" in result["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_start_failure_reply_is_persisted_without_exception_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Failure(RuntimeError):
        code = "model_gateway_auth_failed"

    service = FakeService()
    service.start_error = Failure("response leaked key=sk-never-show-this")
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    _install_model(
        monkeypatch,
        [
            _output(
                "start",
                {
                    "residence": "上海浦东新区",
                    "salary_min": 7000,
                    "salary_max": 9000,
                    "skill": "成本核算",
                    "folders": ["INBOX"],
                },
            )
        ],
    )

    result = await chat.send("筛选浦东成本会计，月薪7000-9000")

    assert result["job"] is None
    content = result["messages"][-1]["content"]
    assert "没有启动筛选" in content
    assert "sk-never-show-this" not in content
    assert (
        service.store.configs["resume_screening_chat"]["messages"][-1]["content"]
        == content
    )


@pytest.mark.asyncio
async def test_protected_attribute_request_can_start_with_job_related_criteria(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    _install_model(
        monkeypatch,
        [
            _output(
                "start",
                {
                    "residence": "上海浦东新区",
                    "salary_min": 7000,
                    "salary_max": 9000,
                    "skill": "成本核算",
                    "folders": ["INBOX"],
                },
            )
        ],
    )

    result = await chat.send("筛选浦东成本会计，月薪7000-9000，年龄不限")

    assert len(service.started) == 1
    reply = result["messages"][-1]["content"]
    assert "本次筛选没有使用年龄" in reply
    assert reply.index("已启动简历筛选") < reply.index("本次筛选没有使用年龄")
    assert "已启动简历筛选" in reply


@pytest.mark.asyncio
async def test_latest_saved_job_provides_progress_when_chat_has_no_job_link() -> None:
    service = FakeService()
    service.store.job_records["latest-job"] = {
        "id": "latest-job",
        "status": "completed",
        "created_at": "2026-11-15T00:00:00+00:00",
        "criteria": {
            "residence": "上海浦东新区",
            "salary_min": 7000,
            "salary_max": 9000,
            "skill": "成本核算",
            "folders": ["imap-folder-inbox"],
        },
        "progress": {"scanned": 522, "processed": 274, "candidates": 274},
        "results": [],
    }
    chat = ScreeningChat(service)  # type: ignore[arg-type]

    result = await chat.send("上次筛选的进度如何？")

    assert result["job"]["id"] == "latest-job"
    reply = result["messages"][-1]["content"]
    assert "已完成" in reply
    assert "已扫描 522 封" in reply
    assert "已分析 274/274 份" in reply
    assert "latest-job" not in reply


@pytest.mark.asyncio
async def test_latest_saved_job_criteria_seed_followup_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    service.store.job_records["latest-job"] = {
        "id": "latest-job",
        "status": "completed",
        "created_at": "2026-11-15T00:00:00+00:00",
        "criteria": {
            "residence": "上海浦东新区",
            "salary_min": 7000,
            "salary_max": 9000,
            "skill": "成本核算",
            "folders": ["imap-folder-inbox"],
        },
        "progress": {"scanned": 522, "processed": 274, "candidates": 274},
        "results": [],
    }
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    payloads: list[dict[str, Any]] = []
    _install_model(
        monkeypatch,
        [_output("clarify", {}, "要继续筛选这些条件吗？")],
        payloads=payloads,
    )

    await chat.send("继续筛选")

    assert (
        payloads[0]["previous_criteria"]
        == service.store.job_records["latest-job"]["criteria"]
    )
    assert service.started == []


@pytest.mark.asyncio
async def test_explain_reply_does_not_add_unrequested_no_job_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    _install_model(
        monkeypatch, [_output("explain", {}, "我可以按岗位技能和薪资条件筛选。")]
    )

    result = await chat.send("你能按哪些条件筛选？")

    assert result["messages"][-1]["content"] == "我可以按岗位技能和薪资条件筛选。"
    assert service.started == []


@pytest.mark.asyncio
async def test_message_length_is_bounded() -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]

    with pytest.raises(ScreeningChatError, match="chat_message_too_long"):
        await chat.send("x" * 2_001)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label", ["密送给", "密件抄送", "BCC:", "暗送", "秘密抄送给", "暗抄送给"]
)
async def test_never_route_or_persist_blind_addresses(label: str) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    result = await chat.send(
        f"帮我写邮件给 a@example.test，{label} private@example.test"
    )
    assert "密送栏" in result["messages"][-1]["content"]
    assert "private@example.test" not in str(service.store.configs)
    assert not service.started


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["安全码为", "授权码：", "security code is "])
async def test_auth_codes_are_not_reused_or_stored(label: str) -> None:
    service = FakeService()
    chat = ScreeningChat(service)  # type: ignore[arg-type]
    message = f"{label}123456"
    result = await chat.send(message)
    assert "未提交给模型" in result["messages"][-1]["content"]
    assert "123456" not in str(service.store.configs)
    assert not chat.model_history([{**result["messages"][0], "content": message}], "")
    assert not service.started


@pytest.mark.asyncio
async def test_mail_reply_persists_right_panel_and_message_link_before_screening_rules() -> (
    None
):
    service = FakeService()
    record = {"id": "outgoing-1", "kind": "forward", "status": "sending"}
    calls: list[dict[str, Any]] = []

    async def handle(
        message: str, history: list[dict[str, Any]], **kwargs: Any
    ) -> dict[str, Any]:
        calls.append({"message": message, "last_role": history[-1]["role"], **kwargs})
        return {
            "reply": "正在转发，请查看右侧状态。",
            "view": "outbox",
            "outbox": record,
        }

    helper = SimpleNamespace(
        handle=handle, outbox=SimpleNamespace(list=lambda: [record])
    )
    chat = ScreeningChat(service, helper)  # type: ignore[arg-type]
    response = await chat.send(
        "把王女士的简历转发到 colleague@example.test", {"job_id": "job-selected"}
    )

    assert response["job"] is None
    assert response["view"] == "outbox"
    assert response["outbox"] == record
    assert response["messages"][-1]["outbox_id"] == "outgoing-1"
    assert service.started == []
    assert calls[0]["context"] == {"job_id": "job-selected"}
    assert calls[0]["last_role"] == "user"
    restored = ScreeningChat(service, helper)  # type: ignore[arg-type]
    assert restored.snapshot()["view"] == "outbox"
    assert restored.snapshot()["outbox_id"] == "outgoing-1"
    assert restored.history()[-1]["outbox_id"] == "outgoing-1"


def test_existing_sent_records_are_the_default_panel_and_selected_record_survives_reload() -> (
    None
):
    service = FakeService()
    records = [
        {"id": "sent-new", "status": "sent"},
        {"id": "draft-old", "status": "draft"},
    ]
    helper = SimpleNamespace(outbox=SimpleNamespace(list=lambda: records))
    chat = ScreeningChat(service, helper)  # type: ignore[arg-type]
    assert chat.snapshot()["view"] == "outbox"
    assert chat.snapshot()["outbox_id"] == "sent-new"
    chat.select_mail(records[1])
    assert ScreeningChat(service, helper).snapshot()["outbox_id"] == "draft-old"  # type: ignore[arg-type]
