"""Focused Frontdesk requests are bound to the visible originals, never the previous draft."""

from dataclasses import replace
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from local_host import selected_mail
from local_host.mail_chat import WorkspaceMailChat
from local_host.mail_outbox import MailOutbox
from local_host.personal import Change, Personal
from local_host.resume_screening import ScreeningError
from local_host.screening_chat import ScreeningChat
from local_host.screening_routes import ChatBody
from local_host.selected_mail import MailSelection
from test_screening_mail import screening, settings  # noqa: F401

FIRST, SECOND = "a" * 64, "b" * 64


def test_organizer_preserves_attachment_name_and_matching_excerpt():
    from local_host.organizer import excerpt

    parsed = dict(
        subject="Example", body_text="Please review", issues=[], attachments=[]
    )
    for name, text in [("PO-8848.pdf", "ok"), ("orders.pdf", "a" * 451 + " PO-8848")]:
        parsed["attachments"] = [dict(name=name, text=text, status="extracted")]
        row, partial = excerpt(parsed, "demo", "整理有关 po-8848 的邮件")
        assert "PO-8848" in row["attachment"] and len(row["attachment"]) <= 450
        assert partial == (len(text) > 450)
    parsed["attachments"] = [
        dict(name="安全码 123456.txt", text="ok", status="extracted")
    ]
    assert excerpt(parsed, "demo", "查附件") is None


@pytest.mark.parametrize(
    "label", ["安全码", "security code", "一次性口令", "授权码", "one-time passcode"]
)
def test_secret_exclusion_in_selected_mail_and_organization(label):
    from local_host.organizer import excerpt

    secret = f"{label} 123456"
    parsed = dict(subject="Example", body_text=secret, issues=[], attachments=[])
    assert excerpt(parsed, "demo") is None
    assert not selected_mail._evidence(1, b"", "", False, parsed)
    parsed.update(
        body_text="ordinary text",
        attachments=[dict(name="test.txt", text=secret, status="extracted")],
    )
    row = selected_mail._evidence(1, b"", "", False, parsed)
    assert row["partial"] and "123456" not in str(row)
    assert excerpt(parsed, "demo") is None


@pytest.mark.parametrize("with_assistant", [False, True])
async def test_same_mail_respects_memory_boundaries(
    screening,  # noqa: F811
    monkeypatch,
    with_assistant,
):
    if with_assistant:
        pytest.importorskip("agentctl")
    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    desk = Personal(
        screening, SimpleNamespace(dashboard=lambda: {"discovery": {"groups": []}})
    )
    if not with_assistant:
        # Reproduce the standalone host reading a desktop user's saved boundaries.
        # Keep actual memory changes but omit the SDK-dependent dashboard view.
        monkeypatch.setattr(
            desk, "dashboard", lambda: {**desk.state(), "scope": desk.key()[9:25]}
        )
    chat = ScreeningChat(screening, personal=desk if with_assistant else None)
    selection = MailSelection(origin="mailbox", ids=[FIRST], action="summary")
    calls = []

    async def read(_):
        return b"Subject: quote\r\n\r\nPlease verify."

    async def model(_settings, *, payload, **kwargs):
        calls.append(payload)
        return {"answer": "已核对。", "action": "summary"}

    async def change(action, **kwargs):
        state = desk.dashboard()
        return await desk.change(
            Change(
                action=action, scope=state["scope"], version=state["version"], **kwargs
            )
        )

    monkeypatch.setattr(chat.mailbox, "original", read)
    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    saved = await change("save", text="marker-0")
    await chat.send("marker-0", selection_request=selection)
    for index, action in enumerate(("forget", "temporary", "normal", "clear"), 1):
        await change(
            action, **({"id": saved["items"][0]["id"]} if action == "forget" else {})
        )
        await chat.send(f"marker-{index}", selection_request=selection)
        assert not calls[-1]["history"] and "marker-0" not in str(calls[-1])
        await chat.send("继续", selection_request=selection)
        assert f"marker-{index}" in str(calls[-1]["history"])
    assert chat.history()[0]["content"] == "marker-0"


async def test_review_scope_history_evidence_drafts(screening, monkeypatch):  # noqa: F811
    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    outbox = MailOutbox(screening)
    chat = ScreeningChat(screening, WorkspaceMailChat(screening, outbox))
    original = EmailMessage()
    original["From"] = "Sender <sender@example.test>"
    original["Reply-To"] = "reply@example.test"
    original["Subject"] = "Factory RFQ"
    original.set_content("Please verify quotation.")
    original.add_attachment("Delivery on Dec 30", filename="schedule.txt")
    original.add_attachment(
        b"logo",
        maintype="image",
        subtype="png",
        filename="logo.png",
        disposition="inline",
    )
    raw = original.as_bytes()

    async def read(key):
        assert key == FIRST
        return raw

    monkeypatch.setattr(chat.mailbox, "original", read)
    monkeypatch.setattr(chat.mailbox, "ensure", lambda: None)
    chat.mailbox.account = screening.store.config("account")
    chat.mailbox.sources = {FIRST: ("INBOX", "42", 1), SECOND: ("INBOX", "42", 2)}
    reader = SimpleNamespace(
        fetch_many_by_uid=lambda *args: [
            SimpleNamespace(uid=i, raw_message=raw, error_code=None) for i in args[-1]
        ]
    )
    monkeypatch.setattr(screening, "reader", lambda _: reader)
    calls = []

    async def model(_settings, *, payload, **kwargs):
        calls.append(payload)
        return {
            "answer": "需要核实交货日期。",
            "action": "forward",
            "sources": [1, 99],
            "body": "请核实。",
            "to": ["bad@example.test"],
        }

    monkeypatch.setattr(selected_mail, "call_structured_model", model)

    def focus(ids, action=None):
        request = ChatBody.model_validate(
            dict(
                message="test",
                context=dict(
                    view="mailbox", mail=dict(origin="mailbox", ids=ids, action=action)
                ),
            )
        )
        return request.context.mail

    result = await chat.send("总结", selection_request=focus([FIRST], "summary"))
    assert not result["outbox"] and result["frontdesk"] == "selected_mail"
    assert "Delivery on Dec 30" in calls[0]["mail"][0]["attachments"][0]["text"]
    assert calls[0]["mail"][0]["attachments"][1]["inline"]
    assert (
        "附件提取到文字 1/1 个 · 内嵌图提取到文字 0/1 张"
        in result["messages"][-1]["content"]
    )
    assert result["messages"][-1]["mail_sources"] == [
        dict(origin="mailbox", id=FIRST, number=1, subject="Factory RFQ")
    ]
    group = await chat.send("比较", selection_request=focus([FIRST, SECOND]))
    assert "2/2" in group["messages"][-1]["content"] and not group["outbox"]
    assert calls[-1]["history"] == [] and not calls[-1]["can_draft"]
    assert not outbox.list()
    await chat.send("还有什么？", selection_request=focus([SECOND, FIRST]))
    assert calls[-1]["history"][0]["text"] == "比较"
    draft = await chat.send(
        "转发给 alice@example.test", selection_request=focus([FIRST])
    )
    assert (
        draft["outbox"]["to"] == ["alice@example.test"]
        and draft["outbox"]["status"] == "draft"
    )
    reply = await chat.send("回复", selection_request=focus([FIRST], "reply"))
    assert (
        reply["outbox"]["to"] == ["reply@example.test"]
        and reply["outbox"]["kind"] == "reply"
    )
    assert len(calls) == 4
    assert all(r["status"] == "draft" for r in outbox.list())
    with pytest.raises(ScreeningError, match="mail_selection_changed"):
        await chat.send("查邮件", selection_request=focus([FIRST, "f" * 64]))
    with pytest.raises(ValidationError):
        focus([FIRST, SECOND], "forward")
    with pytest.raises(ValidationError):
        MailSelection(origin="mailbox", ids=["unlisted"])


async def test_private_message_does_not_reach_model(screening, monkeypatch):  # noqa: F811
    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    chat = ScreeningChat(screening)

    async def read(key):
        return b"Subject: verification code\r\n\r\n123456"

    monkeypatch.setattr(chat.mailbox, "original", read)
    result = await chat.send(
        "总结", selection_request=MailSelection(origin="mailbox", ids=[FIRST])
    )
    assert "受保护" in result["messages"][-1]["content"] and not result["outbox"]


async def test_large_group_reduces_every_batch_before_final_analysis(
    screening,  # noqa: F811
    monkeypatch,
):
    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    chat = ScreeningChat(screening)
    keys = [f"{i:064x}" for i in range(12)]

    async def read(*args):
        for i in range(1, 13):
            yield i, b"Subject: test\r\n\r\n" + b"a " * 3500

    seen = []

    async def model(_settings, *, payload, **kwargs):
        if "can_draft" not in payload:
            seen.extend(m["id"] for m in payload["mail"])
            return {"answer": "批次原件"}
        assert payload["mail"] and all(m == "批次原件" for m in payload["mail"])
        return {"answer": "核对完成", "sources": [2, 8]}

    monkeypatch.setattr(selected_mail, "originals", read)
    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    result = await chat.send(
        "汇总",
        selection_request=MailSelection(origin="mailbox", ids=keys, action="summary"),
    )
    assert sorted(seen) == list(range(1, 13))
    answer = result["messages"][-1]
    assert "12/12" in answer["content"]
    assert [m["id"] for m in answer["mail_sources"]] == [keys[1], keys[7]]
    assert [m["number"] for m in answer["mail_sources"]] == [2, 8]
