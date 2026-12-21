"""A synthetic duplicate with and without an attestation. No gateway calls."""

import pytest

pytest.importorskip("agentctl.embed.harness")
from agentctl.sdk.types import LLMResponse
from local_host.native_frontdesk import WorkspacePorts
from test_native_frontdesk import native as native, desk, screening, settings, call  # noqa: F401
from local_host import personal
from unittest.mock import AsyncMock
from local_host.mail_chat import advisory_review, review_requirements

GROUP = dict(id="alpha", name="项目甲", status="核对", tasks=[], sources=[])
FACT = "星河的英文名是 Star River"


def setup_fact(chat, monkeypatch, text=FACT, quote=FACT):
    monkeypatch.setattr(chat.personal, "groups", lambda: [GROUP])
    model = AsyncMock(
        return_value={
            "items": [
                dict(
                    kind="relationship",
                    project="alpha",
                    text=text,
                    quote=quote,
                    confidence="high",
                )
            ]
        }
    )
    monkeypatch.setattr(personal, "call_structured_model", model)
    return model


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["verified", "no_attestation", "wrong_key", "unknown"])
async def test_duplicate(native, monkeypatch, kind):
    chat, replies, wire, writer = native
    model = setup_fact(chat, monkeypatch)
    text = "请记住，项目甲中" + FACT + "。"
    await chat.personal.remember(text, [])
    state = chat.personal.state()
    if kind == "no_attestation":
        # Possible route to a rejected duplicate, not a claim about D6 private parameters.
        model.return_value["items"][0]["replaces"] = state["items"][0]["id"]
    old = WorkspacePorts.lookup

    async def lookup(self, req):
        value = await old(self, req)
        if kind == "unknown":
            return {"status": "unknown"}
        if kind == "wrong_key":
            return dict(value, action_id="other")
        return value

    monkeypatch.setattr(WorkspacePorts, "lookup", lookup)
    replies.extend(
        [call("remember", request_quote=text), LLMResponse("已核实没有变化。")]
    )
    result = await chat.send(text)
    message = result["messages"][-1]["content"]
    assert chat.personal.state() == state and model.await_count == 2
    assert not writer.await_count and not chat.mail.outbox.list()
    from agentctl.embed import harness

    if not hasattr(harness, "review_items") and kind != "verified":
        assert "已有相同记忆" in message
        assert not result["messages"][-1].get("action_receipts")
        return
    if kind == "verified":
        assert "没有重复保存" in message
        assert result["assist"]["status"] == "completed"
    else:
        assert "已有相同记忆" not in message and "未确认新增或变更" in message
        assert "已核实没有变化" not in message
        if kind in ("wrong_key", "unknown"):
            assert result["assist"]["status"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "no_projection",
        "action_id",
        "work_item_id",
        "brief_version",
        "changed",
        "receipt",
        "status",
        "capability_id",
        "duplicate",
        "new_no_projection",
        "new_ok",
    ],
)
async def test_final_projection(native, monkeypatch, change):
    from agentctl.embed import harness

    if not hasattr(harness, "review_items"):
        pytest.skip("no verified_actions in D6")
    chat, replies, _, writer = native
    model = setup_fact(chat, monkeypatch)
    text = "请记住，项目甲中" + FACT + "。"
    if not change.startswith("new_"):
        await chat.personal.remember(text, [])
    before = chat.personal.state()
    invoke = harness.NativeHarnessClient.invoke

    async def damaged(self, **kwargs):
        result = await invoke(self, **kwargs)
        actions = result["verified_actions"]
        assert len(actions) == 1
        if change.endswith("no_projection"):
            del result["verified_actions"]
        elif change == "duplicate":
            actions.append(actions[0])
        elif change != "new_ok":
            actions[0][change] = True if change == "changed" else "other"
        return result

    monkeypatch.setattr(harness.NativeHarnessClient, "invoke", damaged)
    replies.extend(
        [call("remember", request_quote=text), LLMResponse("已经保存相同记忆。")]
    )
    result = await chat.send(text)
    message = result["messages"][-1]["content"]
    assert model.await_count == (1 if change.startswith("new_") else 2)
    assert chat.personal.state()["version"] == before["version"] + int(
        change.startswith("new_")
    )
    assert not writer.await_count and not chat.mail.outbox.list()
    if change == "new_ok":
        assert "未确认" not in message and "相同记忆" not in message
    else:
        assert (
            "未确认新增或变更" in message
            and "相同记忆" not in message
            and "已保存" not in message
        )


@pytest.mark.parametrize(
    "case,status",
    [
        ("optional", "accepted"),
        ("omitted", "accepted"),
        ("explicit", "revise"),
        ("name", "revise"),
        ("claim", "revise"),
        ("unknown", "unavailable"),
        ("absent", "unavailable"),
        ("overlap", "unavailable"),
        ("extra", "unavailable"),
    ],
)
def test_required_fields(case, status):
    if not advisory_review():
        pytest.skip("no advisory interface")
    hard = {"primary": "met", "alternate": "met", "memory": "absent"}
    notes = ("tone",)
    seen = dict(hard, tone="missing")
    if case == "explicit":
        hard["tone"] = "met"
        notes = ()
    elif case == "omitted":
        del seen["tone"]
    elif case == "name":
        seen["alternate"] = "missing"
    elif case == "claim":
        seen["memory"] = "completed"
    elif case == "unknown":
        seen["memory"] = "unknown"
    elif case == "absent":
        del seen["primary"]
    elif case == "overlap":
        notes = ("primary",)
    elif case == "extra":
        seen["uncertain_fact"] = "met"
    result = review_requirements(expected=hard, observed=seen, advisory=notes)
    assert result["status"] == status
    assert result.get("advisories", []) == (["tone"] if case == "optional" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["optional", "explicit", "bad_reference", "unknown"])
async def test_no_extra_pass_for_style(native, monkeypatch, mode):
    if not advisory_review():
        pytest.skip("new SDK")
    chat, replies, wire, writer = native
    original = WorkspacePorts.review_answer
    verdicts = []

    async def review(self, req):
        verdict = await original(self, req)
        if verdict["status"] == "accepted":
            expected = {"evidence": "met"}
            advisory = ("tone",)
            if mode == "explicit":
                expected["tone"] = "met"
                advisory = ()
            observed = {
                "evidence": "unknown" if mode == "unknown" else "met",
                "tone": "missing" if not verdicts else "met",
            }
            verdict = review_requirements(
                expected=expected, observed=observed, advisory=advisory
            )
        verdicts.append(verdict)
        return verdict

    monkeypatch.setattr(WorkspacePorts, "review_answer", review)
    replies.extend(
        [
            call("search", query="验收"),
            LLMResponse("待核实 [25]" if mode == "bad_reference" else "待核实 [1]"),
            LLMResponse("请核对验收 [1]"),
        ]
    )
    text = "查验收邮件" + ("，请用正式语气" if mode == "explicit" else "")
    result = await chat.send(text)
    corrected = mode in ("explicit", "bad_reference")
    assert len(wire) == 2 + int(corrected)
    assert [v["status"] for v in verdicts] == (
        ["revise", "accepted"]
        if corrected
        else ["unavailable" if mode == "unknown" else "accepted"]
    )
    assert result["assist"]["status"] == (
        "paused" if mode == "unknown" else "completed"
    )
    message = result["messages"][-1]["content"]
    assert "[25]" not in message and "tone" not in message
    if mode == "optional":
        assert verdicts == [{"status": "accepted", "advisories": ["tone"]}]
        assert message == "待核实 [1]"
        assert chat._load_state()["native_log"]["events"][-1]["advisories"] == ["tone"]
    assert writer.await_count == 0 and not chat.mail.outbox.list()
