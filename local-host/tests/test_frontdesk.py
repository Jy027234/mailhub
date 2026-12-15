"""Exercise the embedded coordinator against a controlled gateway and isolated account."""

from types import SimpleNamespace
import json

import pytest
from local_host.ai import _ModelReply
from local_host import personal, project_research
from local_host.personal import Personal, Change, Proposal
from local_host.screening_chat import ScreeningChat
from local_host.resume_screening import ScreeningError

import test_resume_screening_service as fixtures

pytest.importorskip("agentctl", reason="Requires the MailHub desktop Agentctl runtime")
from local_host import frontdesk  # noqa: E402

settings = fixtures.settings
screening = fixtures.screening

pytestmark = pytest.mark.asyncio


def desk_for(fixture):
    service, _ = fixture
    group = dict(
        id="alpha",
        name="项目甲",
        status="等待回复",
        sources=[dict(id="s1", subject="报价")],
        tasks=[
            dict(
                id="t1",
                estimated=True,
                text="确认报价",
                due=personal.now().date().isoformat(),
                done=False,
                source="s1",
            )
        ],
    )
    return Personal(
        service, SimpleNamespace(dashboard=lambda: dict(discovery=dict(groups=[group])))
    )


def action(d, verb, **fields):
    snapshot = d.dashboard()
    return Change(
        action=verb, scope=snapshot["scope"], version=snapshot["version"], **fields
    )


async def test_frontdesk_remembers_with_consent_and_applies_correction(
    screening, monkeypatch
):
    d = desk_for(screening)
    turns = []

    async def gateway(**kwargs):
        turns.append(kwargs["user_prompt"])
        if len(turns) == 1:
            return _ModelReply("{}", "stop")
        if len(turns) > 2:
            return _ModelReply(
                json.dumps(dict(mode="answer", message="你负责核对报价。")), "stop"
            )
        return _ModelReply(
            json.dumps(
                dict(
                    mode="delegate",
                    message="待确认",
                    requirement_brief={"scope": "本项目"},
                    proposed_invocations=[
                        {"capability_id": "mailhub.memory", "arguments": {}}
                    ],
                )
            ),
            "stop",
        )

    async def learn(*args, **kwargs):
        return dict(items=[dict(kind="role", text="核对报价", project="alpha")])

    monkeypatch.setattr(frontdesk, "_request_chat_model", gateway)
    monkeypatch.setattr(personal, "call_structured_model", learn)
    chat = ScreeningChat(d.service, personal=d)
    r = await chat.send("记住我负责核对报价")
    assert r["view"] == "assistant" and r["frontdesk"] == "memory" and len(turns) == 2
    assert not d.context()["preferences"]["confirmed"]
    item = d.state()["items"][0]
    stale = action(d, "clear")
    current = await d.change(action(d, "accept", id=item["id"]))
    assert current["reminders"][0]["role"] == "核对报价"
    with pytest.raises(ScreeningError, match="personal_changed"):
        await d.change(stale)
    r = await chat.send("我负责什么？")
    assert r["frontdesk"] == "answer" and "核对报价" in turns[-1]
    state = d.state()
    assert (
        d.suggest(
            state,
            [
                Proposal(
                    kind="role", text="审批报价", project="alpha", replaces=item["id"]
                )
            ],
            "对话建议",
        )
        == 1
    )
    d.save(d.key(), state)
    updated = await d.change(action(d, "accept", id=state["items"][-1]["id"]))
    assert [i["text"] for i in updated["items"]] == ["审批报价"]
    muted = await d.change(action(d, "dismiss", id=updated["reminders"][0]["id"]))
    assert muted["reminders"][0]["dismissed"]
    await d.change(action(d, "temporary"))
    assert not d.context() and not d.dashboard()["reminders"][0]["role"]
    await d.change(action(d, "normal"))
    await d.change(action(d, "forget", id=updated["items"][0]["id"]))
    assert not d.state()["items"]


async def test_profile_evidence_account_scope_and_draft_preferences(
    screening, monkeypatch
):
    d = desk_for(screening)
    state = d.state()
    assert (
        d.suggest(
            state,
            [
                Proposal(kind="identity", text="甲", evidence=["s1"]),
                Proposal(kind="role", text="审批", project="alpha", evidence=["s2"]),
            ],
            "项目邮件",
            {"s1": ("alpha", "抄送")},
        )
        == 0
    )
    await d.change(action(d, "save", kind="style", text="先说重点"))
    assert d.style() == ["先说重点"]
    style_id = d.state()["items"][0]["id"]
    await d.change(action(d, "disable", id=style_id))
    assert not d.style()
    await d.change(action(d, "enable", id=style_id))
    expired = await d.change(
        action(
            d, "save", text="已交接", kind="role", project="alpha", expires="2000-01-01"
        )
    )
    assert expired["items"][0]["availability"] == "已到期"
    assert not expired["reminders"][0]["role"]
    old = action(d, "clear")
    first = d.store.config("account")
    d.store.set_config("account", {**first, "credential_ref": "another"})
    assert not d.style()
    with pytest.raises(ScreeningError, match="personal_changed"):
        await d.change(old)
    d.store.set_config("account", first)
    assert d.style() == ["先说重点"]
    await d.change(old)
    assert not d.style() and d.state()["paused"]
    assert (
        personal.envelope(
            b"From: sender@example.org\r\nCc: User@example.org\r\n\r\n",
            "user@example.org",
        )[0]
        == "抄送"
    )


async def test_reference_requires_exact_excerpt(screening, monkeypatch, tmp_path):
    d = desk_for(screening)
    quote = "报价提交前先核对客户盖章要求。"
    (tmp_path / "guide.md").write_text(quote, encoding="utf8")
    monkeypatch.setenv("MAILHUB_KNOWLEDGE_DIR", str(tmp_path))
    monkeypatch.delenv("MAILHUB_RESEARCH_FEEDS", raising=False)

    async def model(*args, **kwargs):
        return dict(
            references=[
                dict(id="0", quote=q, summary="检查盖章")
                for q in [quote, "不存在的引用文字样例"]
            ]
        )

    monkeypatch.setattr(project_research, "call_structured_model", model)
    current = await d.change(action(d, "gather", project="alpha"))
    assert (
        len(current["references"]) == 1
        and current["references"][0]["title"] == "guide.md"
    )
    monkeypatch.setenv("MAILHUB_RESEARCH_FEEDS", "https://127.0.0.1/test")
    with pytest.raises(ScreeningError, match="reference_source_invalid"):
        await project_research.public_sources()


async def test_watch_refreshes_only_after_source_change(screening, monkeypatch):
    d = desk_for(screening)
    calls = []

    async def learn(state, style=False):
        calls.append(style)
        state["analyzed"] = d.fingerprint()

    monkeypatch.setattr(d, "learn", learn)
    await d.refresh()
    assert not calls
    await d.change(action(d, "auto"))
    await d.refresh()
    await d.refresh()
    assert calls == [False]
    await d.change(action(d, "pause"))
    d.groups()[0]["sources"].append(dict(id="s2", subject="新邮件"))
    await d.refresh()
    assert calls == [False]
    await d.change(action(d, "resume"))
    await d.refresh()
    assert calls == [False, False]
