"""Exercise the local parsing boundary and reviewable Frontdesk plan together."""

import asyncio
import io
import zipfile
from email.message import EmailMessage

import pytest
from local_host import attachment_parser as parser
from local_host.mail_actions import apply_steps
from local_host.mail_outbox import MailOutbox
from local_host.project_inbox import ProjectInbox
from local_host.screening_chat import ScreeningChat
from local_host.selected_mail import MailSelection
from local_host.resume_screening import ScreeningError
from test_screening_mail import screening, settings  # noqa: F401

KEY = "1" * 64


def sample():
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.test>"
    msg["Subject"] = "Factory RFQ"
    msg["Message-ID"] = "<rfq@example.test>"
    msg.set_content("Verify the shipment next Friday.")
    msg.add_attachment(
        b"test-image", maintype="image", subtype="png", filename="note.png"
    )
    return msg.as_bytes()


def test_bundles_are_bounded_and_omit_blind_envelope(screening, monkeypatch):  # noqa: F811
    monkeypatch.delenv("MAILHUB_PARSECORE_URL", raising=False)
    monkeypatch.setenv("MAILHUB_PARSECORE_PYTHON", "worker")
    monkeypatch.setattr(
        parser, "_local", lambda suffix, data: dict(text="OCR-12", status="extracted")
    )
    inner = EmailMessage()
    inner["Bcc"] = "private@example.test"
    inner.set_content("Shipment 761")
    inner.add_attachment(
        b"picture", maintype="image", subtype="png", filename="confirmation.png"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("sales/RFQ.txt", "报价单")
        z.writestr("../nested.zip", b"ignored")
        z.writestr("unknown.exe", b"untrusted content")
    msg = EmailMessage()
    msg.set_content("Please check")
    msg.add_attachment(inner, filename="forward.eml")
    msg.add_attachment(
        buf.getvalue(), maintype="application", subtype="zip", filename="RFQ.zip"
    )
    mail, bundle = parser.parse_mail(screening, msg.as_bytes(), "a")["attachments"]
    assert "Shipment 761" in mail["text"] and "OCR-12" in mail["text"]
    assert "private@example.test" not in str(mail)
    assert "报价单" in bundle["text"] and "untrusted" not in bundle["text"]
    assert bundle["status"] == "partial"
    monkeypatch.setattr(parser, "MAX_ZIP_EXPANDED_BYTES", 2)
    assert (
        parser.parse_mail(screening, msg.as_bytes(), "b")["attachments"][1]["status"]
        == "unreadable"
    )


def test_service_rejects_stale_publication_and_insecure_host(monkeypatch):
    import httpx

    monkeypatch.setenv("MAILHUB_PARSECORE_URL", "http://external.invalid")
    with pytest.raises(ValueError, match="invalid_parse_service"):
        parser._remote(".png", b"sample")
    monkeypatch.setenv("MAILHUB_PARSECORE_URL", "https://parser.test")
    real_client = httpx.Client

    def handle(request):
        assert request.url.host == "parser.test"
        path = request.url.path
        if path.endswith("/uploads"):
            return httpx.Response(
                200, json={"parsecore_server_file_path": "server/file"}
            )
        if path.endswith("/jobs"):
            return httpx.Response(200, json={"job_id": "job_1", "state": "done"})
        return httpx.Response(
            200, json={"doc_id": path.split("/")[-1], "job": {"job_id": "job_2"}}
        )

    monkeypatch.setattr(
        parser.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )
    with pytest.raises(ValueError, match="unpublished_result"):
        parser._remote(".png", b"sample")


def test_encrypted_attachment_cache_and_fallback(screening, monkeypatch):  # noqa: F811
    seen = []

    def parse(suffix, data):
        seen.append(suffix)
        assert data == b"test-image"
        return dict(text="Reference ABC", status="extracted", pages=1, tables=0)

    monkeypatch.setenv("MAILHUB_PARSECORE_PYTHON", "worker")
    monkeypatch.delenv("MAILHUB_PARSECORE_URL", raising=False)
    monkeypatch.setattr(parser, "_local", parse)
    for scope in ("a", "a", "b"):
        parsed = parser.parse_mail(screening, sample(), scope)
        assert parsed["attachments"][0]["text"] == "Reference ABC"
        assert parsed["attachments"][0]["engine"] == "parsecore"
        assert not parser.needs_parse(screening, parsed)
    assert seen == [".png", ".png"]

    def offline(*args):
        raise TimeoutError

    monkeypatch.setattr(parser, "_local", offline)
    partial = parser.parse_mail(screening, sample(), "c")
    assert partial["body_text"].startswith("Verify")
    assert "parsecore_fallback" in partial["issues"]
    assert partial["attachments"][0]["status"] == "needs_ocr"


async def test_plan_recovers_only_missing_outputs(screening, monkeypatch):  # noqa: F811
    from dataclasses import replace

    pytest.importorskip("agentctl")
    from local_host import frontdesk, selected_mail
    from local_host.personal import Personal
    from local_host.mail_chat import WorkspaceMailChat

    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    projects = ProjectInbox(screening)
    mail = WorkspaceMailChat(screening, MailOutbox(screening))
    chat = ScreeningChat(
        screening,
        mail,
        projects=projects,
        personal=Personal(screening, projects.tracker),
    )
    chat.mailbox.account = screening.store.config("account")
    chat.mailbox.sources = {KEY: ("INBOX", "23", 1)}

    async def original(key):
        return sample()

    async def decide(*args, objectives):
        objectives.extend(["progress", "task", "reply", "reminder"])
        return "mail_plan", ""

    requests = []

    async def model(*args, payload, **kwargs):
        requests.append(payload.get("requested_outputs"))
        item = dict(
            text="核对交货",
            number=1,
            quote="Verify the shipment",
            day="2027-03-01",
            clock="17:00",
            project="RFQ",
        )
        if len(requests) == 1:
            return dict(
                answer="待核对",
                steps=[dict(item, kind="task"), dict(item, kind="event")],
            )
        if len(requests) == 2:
            return dict(
                answer="补充",
                steps=[
                    dict(item, kind="progress"),
                    dict(item, kind="reminder"),
                    dict(item, kind="task", text="重复任务"),
                ],
            )
        return dict(answer="核对完成", action="reply", body="Thank you.")

    monkeypatch.setattr(chat.mailbox, "original", original)
    monkeypatch.setattr(frontdesk, "decide", decide)
    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    reply = await chat.send(
        "更新进展，加待办，17点提醒，起草回复",
        selection_request=MailSelection(origin="mailbox", ids=[KEY]),
    )
    assert requests[1] == ["progress", "reminder"] and len(requests) == 3
    assert reply["outbox"]["status"] == "draft"
    entry = reply["messages"][-1]
    assert [s["kind"] for s in entry["steps"]] == ["task", "progress", "event"]
    assert entry["steps"][-1]["remind"]
    assert not projects.tracker.current()[1]
    apply_steps(chat, entry["id"], True, 0)
    saved = apply_steps(chat, entry["id"], False)
    assert saved["messages"][-1]["resolution"] == "已应用 2 项、已忽略 1 项"
    assert not projects.tracker.current()[1]["report"]["groups"][0]["tasks"]
    captured = []

    async def clarify(_settings, question, context, *, objectives, priority=None):
        captured.append(context["conversation"])
        return "clarify", "要继续哪一项？"

    async def unexpected_read(key):
        pytest.fail("clarification must stop before opening the original")

    monkeypatch.setattr(frontdesk, "decide", clarify)
    monkeypatch.setattr(chat.mailbox, "original", unexpected_read)
    for key in (KEY, "2" * 64):
        follow = await chat.send(
            "继续", selection_request=MailSelection(origin="mailbox", ids=[key])
        )
        assert follow["messages"][-1]["content"] == "要继续哪一项？"
    assert captured[0][0]["text"].startswith("更新进展")
    assert [s["outcome"] for s in captured[0][-1]["steps"]] == [
        "已忽略",
        "已应用",
        "已应用",
    ]
    assert captured[0][-1]["draft_status"] == "draft"
    assert captured[1] == [] and len(requests) == 3


@pytest.mark.parametrize(
    "route,goals,question",
    [
        ("mail_review", [], "只总结，不要回复或转发"),
        ("mail", ["reply"], "请起草回复"),
        ("mail_plan", ["reply"], "起草回复，不要创建待办"),
        ("mail_plan", ["task"], "为这封邮件加一条待办"),
    ],
)
async def test_selected_mail_rejects_unrequested_outputs(
    screening,  # noqa: F811
    monkeypatch,
    route,
    goals,
    question,
):
    from dataclasses import replace

    pytest.importorskip("agentctl")
    from local_host import frontdesk, selected_mail
    from local_host.personal import Personal
    from local_host.mail_chat import WorkspaceMailChat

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
    chat.mailbox.account = screening.store.config("account")
    chat.mailbox.sources = {KEY: ("INBOX", "23", 1)}

    async def original(key):
        return sample()

    async def decide(*args, objectives):
        objectives.extend(goals)
        return route, ""

    async def model(*args, payload, **kwargs):
        assert payload["can_draft"] == ("reply" in goals)
        task = dict(
            project="RFQ", text="Verify shipment", quote="Verify the shipment", number=1
        )
        return dict(
            answer="核对交货",
            action="forward",
            body="未经请求的转发",
            steps=[dict(task, kind="task"), dict(task, kind="progress")],
        )

    monkeypatch.setattr(chat.mailbox, "original", original)
    monkeypatch.setattr(frontdesk, "decide", decide)
    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    reply = await chat.send(
        question, selection_request=MailSelection(origin="mailbox", ids=[KEY])
    )
    assert not reply["outbox"] and not outbox.list()
    entry = reply["messages"][-1]
    assert [s["kind"] for s in entry.get("steps", [])] == (
        ["task"] if "task" in goals else []
    )
    if "reply" in goals:
        assert "未生成草稿" in entry["content"]


async def test_standalone_reminder_links_its_source_beyond_top_five(
    screening,  # noqa: F811
    monkeypatch,
):
    from dataclasses import replace
    from local_host import selected_mail

    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    chat = ScreeningChat(screening, projects=ProjectInbox(screening))
    keys = [f"{i:064x}" for i in range(6)]
    chat.mailbox.account = screening.store.config("account")
    chat.mailbox.sources = {k: ("INBOX", "23", i) for i, k in enumerate(keys, 1)}

    async def read(*args):
        for n in range(1, 7):
            yield n, sample()

    async def model(*args, payload, **kwargs):
        assert payload["requested_outputs"] == ["reminder"]
        item = dict(
            number=6,
            quote="Verify the shipment",
            project="RFQ",
            text="核对交货",
            day="2027-03-01",
            clock="17:00",
        )
        return dict(
            answer="核实交货",
            sources=[1, 2, 3, 4, 5],
            steps=[dict(item, kind="progress"), dict(item, kind="reminder")],
        )

    monkeypatch.setattr(selected_mail, "originals", read)
    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    reply = await chat.send(
        "核实并设提醒", selection_request=MailSelection(origin="mailbox", ids=keys)
    )
    message = reply["messages"][-1]
    assert len(message["steps"]) == 1 and message["steps"][0]["remind"]
    assert [link["id"] for link in message["mail_sources"]] == keys


@pytest.mark.parametrize("review", [False, True])
async def test_plan_is_explicit_evidence_bound_and_idempotent(
    screening,  # noqa: F811
    monkeypatch,
    review,
):
    from dataclasses import replace
    from local_host import selected_mail

    screening.settings = replace(
        screening.settings, ai_gateway_url="https://test.example/v1"
    )
    projects = ProjectInbox(screening)
    chat = ScreeningChat(screening, projects=projects)
    chat.mailbox.account = screening.store.config("account")
    chat.mailbox.sources = {KEY: ("INBOX", "23", 1)}

    async def original(key):
        return sample()

    monkeypatch.setattr(chat.mailbox, "original", original)

    async def model(*args, **kwargs):
        item = dict(
            project="RFQ",
            text="Verify the shipment",
            day="2027-01-04",
            number=1,
            quote="Verify the shipment",
        )
        return dict(
            answer="Review",
            sources=[1],
            steps=[
                dict(item, kind="task"),
                dict(item, kind="progress"),
                dict(item, kind="event", clock="17:00", remind=True),
                dict(item, kind="event", remind=True),
                dict(item, kind="task", quote="Invented evidence"),
            ],
        )

    monkeypatch.setattr(selected_mail, "call_structured_model", model)
    reply = await chat.send(
        "更新进展，创建待办并设提醒",
        selection_request=MailSelection(origin="mailbox", ids=[KEY]),
    )
    entry = reply["messages"][-1]
    assert len(entry["steps"]) == 3
    assert not projects.tracker.current()[1]
    from local_host.project_tracking import discovery_key
    from local_host.resume_screening import cache_key

    if review:
        account, state = projects.tracker.current()
        projects.tracker.upgrade(account, state)
        state["review"].append({"id": "17"})
        state["sources"]["17"] = dict(folder="INBOX", validity="23", uid=1)
        screening.store.set_config(discovery_key(account), state)
        for _ in range(2):
            part = apply_steps(chat, entry["id"], False, 2)["messages"][-1]
            assert part["steps"][2]["outcome"] == "已应用" and not part.get(
                "resolution"
            )
            assert len(projects.tracker.current()[1]["report"]["events"]) == 1
            assert not projects.tracker.current()[1]["report"]["groups"]
    for _ in range(2):
        applied = apply_steps(chat, entry["id"], False)
        assert applied["messages"][-1]["resolution"] == "已应用 3 项"
    report = projects.tracker.dashboard()["discovery"]
    assert len(report["events"]) == 1 and len(report["groups"][0]["tasks"]) == 1
    assert report["events"][0]["remind"] is True
    assert report["groups"][0]["status"] == "Verify the shipment"
    _, state = projects.tracker.current()
    assert report["review"] == []
    assert state["ids"][cache_key("<rfq@example.test>")] == report["groups"][0]["id"]
    assert state["tracking"]["folders"]["INBOX"]["seen"] == [1]
    assert len(report["groups"][0]["sources"]) == 1
    if review:
        assert report["groups"][0]["sources"][0]["id"] == "17"
    previous = screening.store.config("account")
    screening.store.set_config("account", {**previous, "credential_ref": "unrelated"})
    with pytest.raises(ScreeningError):
        apply_steps(chat, entry["id"], False)


async def test_malformed_sender_can_only_make_an_unaddressed_draft(screening):  # noqa: F811
    outbox = MailOutbox(screening)
    record = await outbox.from_original(
        raw=b"From: Example, Co <sender@example.test>\r\nSubject: Test\r\n\r\nText",
        sender="screening@example.test",
        action="reply",
        to=[],
        body_text="Received",
    )
    assert record["status"] == "draft" and record["to"] == []


async def test_cancel_review_does_not_add_history_or_drafts(screening, monkeypatch):  # noqa: F811
    chat = ScreeningChat(screening)
    entered = asyncio.Event()

    async def slow(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("local_host.screening_chat.review_selection", slow)
    task = asyncio.create_task(
        chat.send("总结", selection_request=MailSelection(origin="mailbox", ids=[KEY]))
    )
    await asyncio.wait_for(entered.wait(), 2)
    chat.progress["cancelled"] = True
    chat.review_task.cancel()
    assert (await task)["frontdesk"] == "cancelled"
    assert not chat.history() and not chat.progress and not chat.review_task
