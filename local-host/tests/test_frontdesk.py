"""Exercise the embedded coordinator against a controlled gateway and isolated account."""

from types import SimpleNamespace
import json

import pytest
from local_host.ai import _ModelReply
from local_host import personal, project_research
from local_host.personal import Personal, Change, Proposal
from local_host.screening_chat import ScreeningChat, ScreeningChatError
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
        sources=[dict(id="s1", subject="报价", direction="收件")],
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


async def test_greeting_preserves_history_without_reading_projects_or_routing(
    screening, monkeypatch
):
    desk = desk_for(screening)
    chat = ScreeningChat(desk.service, personal=desk)
    tid = chat.snapshot()["conversation"]["id"]
    with monkeypatch.context() as patch:
        patch.setattr(desk, "groups", lambda: pytest.fail("read projects"))
        patch.setattr(frontdesk, "decide", lambda *a, **kw: pytest.fail("called model"))
        for greeting in ("你好", "您好！", "在吗？", "Hello"):
            reply = await chat.send(greeting, {"view": "projects"}, conversation_id=tid)
            assert reply["frontdesk"] == "greeting" and reply["view"] == "projects"
            assert reply["messages"][-2]["content"] == greeting
            assert reply["messages"][-1]["role"] == "assistant"
    assert len(chat.history()) == 8
    assert not chat.model_history(chat.history(), "")
    with pytest.raises(ScreeningChatError, match="chat_thread_changed"):
        await chat.send("你好", conversation_id="f" * 32)
    requests = []

    async def decide(settings, text, context, **kwargs):
        requests.append((text, context["selected"]))
        return "answer", "已收到问题。"

    monkeypatch.setattr(frontdesk, "decide", decide)
    await chat.send("你好，今天要跟进哪些项目？")
    await chat.send("你好", {"outbox_id": "draft"})
    assert requests == [
        ("你好，今天要跟进哪些项目？", {}),
        ("你好", {"outbox_id": "draft"}),
    ]


async def test_routing_prompt_keeps_policy_tools_and_observations():
    tool = dict(
        capability_id="mailhub.project",
        title="查项目",
        description="查项目和待办",
        score_breakdown={"lexical": 0.1},
        required_scopes=["workspace.read"],
        governance=dict(mode_if_selected="delegate"),
        input_schema={"type": "object"},
    )
    data = dict(
        user_request="进展？",
        candidate_capabilities=[tool],
        routing_policy={"safety": "preserve"},
        context_summary=dict(title="must stay", query_language="zh"),
        read_assist={"observations": [1]},
    )
    compact = json.loads(frontdesk.routing_prompt(json.dumps(data, ensure_ascii=False)))
    assert compact.pop("candidate_capabilities") == [
        {k: v for k, v in tool.items() if k not in ("title", "score_breakdown")}
    ]
    assert compact == {k: v for k, v in data.items() if k != "candidate_capabilities"}


async def test_agentctl_selected_mail_objectives(screening, monkeypatch):
    async def gateway(**kwargs):
        return _ModelReply(
            json.dumps(
                dict(
                    mode="delegate",
                    message="核对原件",
                    requirement_brief={"user_goal": "整理并跟进"},
                    proposed_invocations=[
                        {
                            "capability_id": "mailhub.mail_plan",
                            "arguments": {
                                "objectives": [
                                    "progress",
                                    "event",
                                    "reply",
                                    "event",
                                    "send",
                                ]
                            },
                        }
                    ],
                )
            ),
            "stop",
        )

    monkeypatch.setattr(frontdesk, "_request_chat_model", gateway)
    goals = []
    route, _ = await frontdesk.decide(
        screening[0].settings,
        "整理并跟进",
        {"selected_mail": {"count": 1}},
        objectives=goals,
    )
    assert route == "mail_plan" and goals == ["progress", "event", "reply"]


@pytest.mark.parametrize("selected", [False, True])
async def test_priority_delegation_updates_workday_and_reminders(
    screening, monkeypatch, selected
):
    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "legacy")
    from local_host import workday
    from local_host.selected_mail import MailSelection

    person = desk_for(screening)
    first = person.groups()[0]
    first.update(name="试点申请", latest=str(workday.today()))
    first["sources"][0].update(at=str(workday.today()), label="报价")
    second = dict(
        first, id="beta", name="日常询价", tasks=[dict(first["tasks"][0], id="t2")]
    )
    groups = [first, second]
    person.tracker.dashboard = lambda: dict(discovery=dict(groups=groups))
    state = person.state()
    state["brief"] = dict(
        tag=workday.version(person, groups),
        today="",
        week="",
        risk="",
        order=[dict(id="t2", level="high"), dict(id="t1", level="normal")],
    )
    person.save(person.key(), state)
    message = "把申请项目置顶，询价不做高优先级"

    async def gateway(**kwargs):
        assert "priority_projects" in kwargs["user_prompt"]
        return _ModelReply(
            json.dumps(
                dict(
                    mode="delegate",
                    message="我会调整项目。",
                    proposed_invocations=[
                        dict(
                            capability_id="mailhub.project_priority",
                            arguments=dict(
                                quote=message,
                                changes=[
                                    dict(ref="P1", action="pin"),
                                    dict(ref="P2", action="lower"),
                                ],
                            ),
                        )
                    ],
                )
            ),
            "stop",
        )

    monkeypatch.setattr(frontdesk, "_request_chat_model", gateway)
    chat = ScreeningChat(person.service, personal=person)
    choice = MailSelection(origin="mailbox", ids=["a" * 64]) if selected else None
    reply = await chat.send(message, selection_request=choice)
    assert reply["frontdesk"] == "project_priority" and reply["view"] == "projects"
    assert "已置顶：试点申请" in reply["messages"][-1]["content"]
    assert not person.state()["items"]
    report = dict(groups=groups, markdown="")
    workday.enrich(person, report)
    assert [p["id"] for p in report["priorities"]] == ["t1"]
    assert [(r["task"], r["high"]) for r in person.dashboard()["reminders"]] == [
        ("t1", True),
        ("t2", False),
    ]
    first["tasks"].append(dict(first["tasks"][0], id="t3", due=None))
    workday.enrich(person, report)
    assert report["agenda"]["meta"]["t3"]["high"]
    await person.change(action(person, "lower", id="t3"))
    workday.enrich(person, report)
    assert not report["agenda"]["meta"]["t3"]["high"]
    await person.change(action(person, "reset_project_rank", project="alpha"))
    assert person.state()["project_marks"] == {"beta": "lower"}


@pytest.mark.parametrize("selected", [False, True])
async def test_priority_replay_after_later_edit_never_restores_old_mark(
    screening, monkeypatch, selected
):
    from local_host.selected_mail import MailSelection

    person = desk_for(screening)
    chat = ScreeningChat(person.service, personal=person)
    choice = MailSelection(origin="mailbox", ids=["a" * 64]) if selected else None
    first, second = "把项目甲置顶", "把项目甲降低优先级"
    calls = []

    async def decide(settings, text, context, **kwargs):
        calls.append(text)
        kwargs["priority"].update(
            quote=text,
            changes=[dict(ref="P1", action="pin" if text == first else "lower")],
        )
        return "project_priority", ""

    monkeypatch.setattr(frontdesk, "decide", decide)
    await chat.send(first, selection_request=choice, run_id="a" * 32)
    assert person.state()["project_marks"] == {"alpha": "pin"}
    await chat.send(second, selection_request=choice, run_id="b" * 32)
    assert person.state()["project_marks"] == {"alpha": "lower"}
    restored = ScreeningChat(person.service, personal=person)
    prior = await restored.send(first, selection_request=choice, run_id="a" * 32)
    assert prior["replayed"] and prior["action_receipts"][0]["status"] == "completed"
    assert person.state()["project_marks"] == {"alpha": "lower"}
    with pytest.raises(ScreeningError, match="mail_selection_changed"):
        await restored.send(second, selection_request=choice, run_id="a" * 32)
    assert calls == [first, second]


async def test_priority_rejects_stale_unknown_or_conflicting_targets(screening):
    d = desk_for(screening)
    request = personal.ProjectPriority(d, d.state(), d.groups())
    first = dict(ref="P1", action="pin")
    for bad in [
        dict(ref="P2", action="pin"),
        dict(ref="P1", action="lower"),
        dict(ref="P1", action="send"),
    ]:
        request.arguments = dict(quote="置顶", changes=[first, bad])
        assert "未修改" in request.apply(d, "置顶")
    request.arguments = dict(quote="置顶", changes=[first])
    assert "未修改" in request.apply(d, "目前有哪些项目？")
    assert not d.state().get("project_marks")
    await d.change(action(d, "temporary"))
    with pytest.raises(ScreeningError, match="personal_changed"):
        request.apply(d, "置顶")
    temporary = personal.ProjectPriority(d, d.state(), d.groups())
    temporary.arguments = request.arguments
    assert "临时对话" in temporary.apply(d, "置顶")
    assert not d.state().get("project_marks")


async def test_explicit_reminder_preferences_and_escalation_signals(
    screening, monkeypatch
):
    monkeypatch.setenv("MAILHUB_WECOM_TOKEN", "dummy")
    d = desk_for(screening)
    with pytest.raises(ScreeningError, match="chat_action_invalid"):
        await d.change(action(d, "delivery", id="both"))
    await d.change(action(d, "channel", id="wecom"))
    with pytest.raises(ScreeningError, match="chat_action_invalid"):
        await d.change(action(d, "delivery", id="anything"))
    assert (await d.change(action(d, "delivery", id="both")))["delivery"] == "both"
    item = d.groups()[0]["tasks"][0]
    item["due"] = "2020-01-01"
    assert not d.dashboard()["reminders"][0]["overdue"]
    item["estimated"] = False
    row = (await d.change(action(d, "pin", id=item["id"])))["reminders"][0]
    assert row["overdue"] and row["high"]
    lowered = await d.change(action(d, "lower", id=item["id"]))
    assert not lowered["reminders"][0]["high"]
    assert "delivery" not in await d.change(action(d, "channel", id=""))
    item["done"] = True
    assert not d.dashboard()["reminders"]


async def test_unscheduled_priority_review_is_distinct_from_a_deadline(screening):
    from local_host.workday import version

    d = desk_for(screening)
    tasks = d.groups()[0]["tasks"]
    item = tasks[0]
    item.update(due=None, estimated=False)
    assert not d.dashboard()["reminders"]
    tasks.append(dict(item, id="scheduled", due=personal.now().date().isoformat()))
    state = d.state()
    state["brief"] = dict(
        tag=version(d, d.groups()), order=[dict(id="t1", level="high")]
    )
    d.save(d.key(), state)
    dated, review = d.dashboard()["reminders"]
    assert dated["kind"] == "deadline"
    assert review["kind"] == "review" and review["high"] and review["source"] == "s1"
    assert review["due"] is None and not review["overdue"] and not review["estimated"]
    assert (await d.change(action(d, "lower", id="t1")))["reminders"] == [dated]
    await d.change(action(d, "pin", id="t1"))
    later = await d.change(action(d, "snooze", id=review["id"]))
    assert later["reminders"][1]["snooze"] and later["reminders"][1]["dismissed"]
    ignored = await d.change(action(d, "dismiss", id=review["id"]))
    assert ignored["reminders"][1]["dismissed"] and not item["done"]
    item["due"] = "2020-01-01"
    first = d.dashboard()["reminders"][0]
    assert first["id"] != review["id"] and first["overdue"] and not first["dismissed"]
    item.update(due=None, done=True)
    assert d.dashboard()["reminders"] == [dated]


async def test_frontdesk_remembers_with_consent_and_applies_correction(
    screening, monkeypatch
):
    monkeypatch.setenv("MAILHUB_FRONTDESK_ENGINE", "legacy")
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
    reminder = updated["reminders"][0]["id"]
    later = await d.change(action(d, "snooze", id=reminder))
    assert later["reminders"][0]["dismissed"] and later["reminders"][0]["snooze"]
    restored = await d.change(action(d, "restore", id=reminder))
    assert (
        not restored["reminders"][0]["dismissed"]
        and not restored["reminders"][0]["snooze"]
    )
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


async def test_manual_excerpt_survives_automatic_refresh(screening, monkeypatch):
    d = desk_for(screening)

    async def gather(settings, groups, project, text):
        return [
            dict(
                project=project,
                source="补充资料" if text else "知识库",
                title="报价",
                quote=text or "检查交期",
            )
        ]

    monkeypatch.setattr(project_research, "gather", gather)
    for text in ("记得核对报价", "", ""):
        result = await d.change(action(d, "gather", project="alpha", text=text))
    note, auto = result["references"]
    assert note["manual"] and note["quote"] == "记得核对报价"
    result = await d.change(action(d, "remove_reference", id=note["id"]))
    assert result["references"] == [auto]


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
    from local_host.workday_automation import learn_updates

    await d.change(action(d, "subscribe", project="alpha"))
    await learn_updates(d, personal.now())
    current = d.dashboard()
    assert current["research_status"]["alpha"]["result"] == "已更新"
    version = current["version"]
    await learn_updates(d, personal.now())
    assert d.state()["version"] == version
    await d.change(action(d, "unsubscribe", project="alpha"))
    assert not d.state()["subscriptions"]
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
    assert d.state()["auto"] and d.state()["auto_style"]
    await d.change(action(d, "manual"))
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


async def test_automatic_learning_and_tentative_roles_are_not_assignments(screening):
    d = desk_for(screening)
    state = d.state()
    evidence = {"s1": ("alpha", "本人发出"), "s2": ("alpha", "抄送")}
    assert (
        d.suggest(
            state,
            [
                Proposal(kind="style", text="简短直接", evidence=["s1"]),
                Proposal(
                    kind="role", project="alpha", text="可能参与协调", evidence=["s1"]
                ),
                Proposal(
                    kind="relationship",
                    project="alpha",
                    text="对方是客户",
                    evidence=["s1"],
                ),
                Proposal(
                    kind="role", project="alpha", text="负责审批", evidence=["s2"]
                ),
                Proposal(
                    kind="focus",
                    project="alpha",
                    text="待定",
                    question="是否仍在跟进？",
                    evidence=["s1"],
                ),
            ],
            "项目邮件",
            evidence,
        )
        == 3
    )
    d.save(d.key(), state)
    profile = d.context()["preferences"]
    assert not profile["confirmed"] and len(profile["tentative"]) == 1
    assert d.style() == ["简短直接"] and not d.dashboard()["reminders"][0]["role"]
    ref = profile["learned"][0]["id"]
    state = d.state()
    next(m for m in state["items"] if m["id"] == ref)["correspondents"] = [
        personal.cache_key(d.key(), "contact@example.test")
    ]
    d.save(d.key(), state)
    assert d.style(["Contact@example.test"]) == ["与此收件人有往来依据 · 简短直接"]
    assert d.style(["other@example.test"]) == ["简短直接"]
    assert "correspondents" not in str(d.dashboard())
    await d.change(action(d, "disable", id=ref))
    assert not d.style()
    await d.change(action(d, "enable", id=ref))
    assert d.style()
    d.groups()[0]["sources"].clear()
    assert not d.style() and not d.context()["preferences"]["tentative"]


async def test_direct_correction_retires_previous_role_and_remembers_history(
    screening, monkeypatch
):
    d = desk_for(screening)
    old = await d.change(
        action(d, "save", kind="role", project="alpha", text="负责交付")
    )
    ref = old["items"][0]["id"]

    async def model(*args, **kwargs):
        return dict(
            items=[
                dict(
                    kind="role",
                    text="只关注风险",
                    quote="只关注风险",
                    ownership="observer",
                    risks_only=True,
                    confidence="high",
                    project="alpha",
                    replaces=ref,
                )
            ]
        )

    monkeypatch.setattr(personal, "call_structured_model", model)
    await d.remember("已交接给同事，我只关注风险", [])
    facts = d.context()["preferences"]["confirmed"]
    assert (
        len(facts) == 1
        and facts[0]["value"] == "只关注风险"
        and facts[0]["ownership"] == "observer"
        and facts[0]["risks_only"]
    )
    assert d.dashboard()["items"][0]["history"][0]["text"] == "负责交付"
    assert d.state()["recall_after"]
    from local_host.workday import version

    state = d.state()
    state["brief"] = dict(
        tag=version(d, d.groups()), order=[dict(id="t1", level="normal")]
    )
    d.save(d.key(), state)
    assert not d.dashboard()["reminders"]
    # An older editor only sends the visible text, project, kind and new expiry.
    role = dict(id=ref, project="alpha", kind="role", text="只关注风险")
    saved = await d.change(action(d, "save", **role, expires="2099-01-01"))
    assert not saved["reminders"]
    assert saved["items"][0]["ownership"] == "observer"
    assert saved["items"][0]["risks_only"] is True
    assert saved["items"][0]["expires"] == "2099-01-01"
    await d.change(action(d, "pin", id="t1"))
    assert d.dashboard()["reminders"]
    await d.change(action(d, "reset_rank", id="t1"))
    role["text"] = "重新负责交付"
    restored = await d.change(
        action(d, "save", **role, ownership="owner", risks_only=False)
    )
    assert restored["items"][0]["ownership"] == "owner"
    assert restored["items"][0]["risks_only"] is False
    assert restored["reminders"]
    await d.change(action(d, "forget", id=ref))
    assert not d.state()["items"]


async def test_role_settings_are_scoped_to_the_edited_project(screening):
    d = desk_for(screening)
    groups = [
        *d.groups(),
        dict(id="beta", name="项目乙", status="", tasks=[], sources=[]),
    ]
    d.tracker.dashboard = lambda: dict(discovery=dict(groups=groups))
    saved = await d.change(
        action(
            d,
            "save",
            project="alpha",
            text="交接",
            kind="role",
            ownership="observer",
            risks_only=True,
        )
    )
    ref = saved["items"][0]["id"]
    changed = await d.change(
        action(d, "save", id=ref, kind="role", project="beta", text="跟进进度")
    )
    assert changed["items"][0]["ownership"] == "unknown"
    assert not changed["items"][0]["risks_only"]
    updated = await d.change(
        action(
            d,
            "save",
            id=ref,
            kind="focus",
            project="beta",
            text="交付日期",
            ownership="owner",
            risks_only=True,
        )
    )
    assert "ownership" not in updated["items"][0]
    assert "risks_only" not in updated["items"][0]


async def test_project_attention_is_scoped_and_pause_is_respected(screening):
    d = desk_for(screening)
    scope = d.key()[9:25]
    d.observe("another", "alpha", "open")
    assert not d.activity()
    d.observe(scope, "alpha", "open")
    d.observe(scope, "alpha", "ask")
    day = next(iter(d.activity()))
    assert d.activity()[day]["alpha"] == dict(open=1, ask=1)
    await d.change(action(d, "pause"))
    d.observe(scope, "alpha", "open")
    assert d.activity()[day]["alpha"]["open"] == 1
    await d.change(action(d, "clear"))
    assert not d.activity()
