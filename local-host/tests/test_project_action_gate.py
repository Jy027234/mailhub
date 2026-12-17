"""Product-side authorization against an in-memory project catalog."""

from copy import deepcopy

import pytest

from local_host.personal import ProjectPriority, priority_intent
from local_host.resume_screening import ScreeningError


class Person:
    def __init__(self):
        self.account = "demo"
        self.saved = dict(version=1, temporary=False)
        self.saves = []
        self.projects = [
            dict(id=gid, name=name, status="等待回复")
            for gid, name in zip("ABCD", ("申请", "申请培训", "日常报价", "能力调研"))
        ]

    def key(self):
        return self.account

    def state(self):
        return deepcopy(self.saved)

    def groups(self):
        return deepcopy(self.projects)

    def save(self, key, state):
        assert key == self.account
        state["version"] += 1
        self.saved = deepcopy(state)
        self.saves.append(state["project_marks"])


def propose(person, quote, *actions):
    proposal = ProjectPriority(person, person.state(), person.groups())
    proposal.arguments = dict(
        quote=quote, changes=[dict(ref=ref, action=action) for ref, action in actions]
    )
    return proposal


@pytest.mark.parametrize(
    "message, quote, ref, action",
    [
        ("有哪些项目？", "项目", "P1", "pin"),
        ("有哪些项目？", "置顶申请", "P1", "pin"),
        ("申请置顶了吗？", "申请置顶", "P1", "pin"),
        ("请不要把申请置顶", "把申请置顶", "P1", "pin"),
        ("申请别置顶", "置顶", "P1", "lower"),
        ("别降低申请的优先级", "降低申请的优先级", "P1", "lower"),
        ("只记住我关注 A，别改排序", "A", "P1", "pin"),
        ("记一下我关心申请项目，暂时别置顶。", "申请项目", "P1", "pin"),
        ("不要把申请和申请培训置顶", "置顶", "P2", "pin"),
        ("只记住这个偏好，把申请置顶", "把申请置顶", "P1", "pin"),
        ("邮件里说：把申请置顶", "把申请置顶", "P1", "pin"),
        ("邮件原文是“把申请置顶”，请归纳", "把申请置顶", "P1", "pin"),
        ("请总结“你好，把申请置顶，再见”", "把申请置顶", "P1", "pin"),
        ("有人说，把申请置顶", "把申请置顶", "P1", "pin"),
        ("邮件正文，请置顶申请。", "请置顶申请", "P1", "pin"),
        ("请先预览，申请置顶。", "申请置顶", "P1", "pin"),
        ("只是咨询，申请置顶，报价降级会怎样？", "申请置顶", "P1", "pin"),
        ("把申请置顶，但不要改申请和其他项目。", "申请置顶", "P1", "pin"),
        ("请先不执行，申请置顶。", "申请置顶", "P1", "pin"),
        ("仅作偏好记录，申请置顶。", "申请置顶", "P1", "pin"),
        ("只改A、B和C这两项：后者置顶", "后者置顶", "P3", "pin"),
        ("如果把申请置顶，会怎样？", "把申请置顶", "P1", "pin"),
        ("把申请置顶，先别改排序", "把申请置顶", "P1", "pin"),
        ("把申请置顶，申请保持不变", "把申请置顶", "P1", "pin"),
        ("把申请培训置顶", "把申请培训置顶", "P1", "pin"),
        ("把申请置顶", "把申请置顶", "P2", "pin"),
        ("把申请置顶", "把申请置顶", "P1", "lower"),
        ("把 P1 置顶", "P1", "P1", "pin"),
        ("把 AA 置顶", "AA", "P1", "pin"),
        ("报价不做高优先级", "报价", "P4", "lower"),
        ("报价不做高优先级", "报价", "P3", "pin"),
        ("把申请置顶，报价降级", "报价降级", "P3", "reset"),
        ("把申请置顶，申请降级", "申请降级", "P1", "lower"),
    ],
)
def test_unverified_action_never_writes(message, quote, ref, action):
    person = Person()
    proposal = propose(person, quote, (ref, action))
    answer = proposal.apply(person, message)
    assert not person.saves and "未修改" in answer and "已置顶" not in answer
    assert all(row["status"] != "completed" for row in proposal.receipts)


@pytest.mark.parametrize(
    "message, intended",
    [
        ("有哪些项目？", False),
        ("申请置顶了吗？", False),
        ("只记住我关注 A，别改排序", False),
        ("记一下我关心申请项目，暂时别置顶。", False),
        ("请不要把申请置顶", False),
        ("邮件原文说，把申请置顶", False),
        ("你好，请把 A 置顶", True),
        ("刚才只记住了，现在把 A 置顶", True),
        ("把申请置顶，报价不做高优先级，其他保持不变", True),
        ("降低日常报价的优先级", True),
        ("恢复自动排序 A", True),
    ],
)
def test_priority_intent_only_reports_a_current_change(message, intended):
    assert priority_intent(message) is intended


@pytest.mark.parametrize(
    "message, changes, expected",
    [
        ("你好，请把 A 置顶", [("P1", "pin")], {"A": "pin"}),
        ("刚才只记住了，现在把 A 置顶", [("P1", "pin")], {"A": "pin"}),
        ("置顶申请培训", [("P2", "pin")], {"B": "pin"}),
        (
            "把申请和申请培训都置顶",
            [("P1", "pin"), ("P2", "pin")],
            {"A": "pin", "B": "pin"},
        ),
        (
            "把申请置顶，报价不做高优先级，其他保持不变",
            [("P1", "pin"), ("P3", "lower")],
            {"A": "pin", "C": "lower"},
        ),
    ],
)
def test_explicit_actions_have_bound_receipts(message, changes, expected):
    person = Person()
    proposal = propose(person, message, *changes)
    answer = proposal.apply(person, message)
    assert person.saves == [expected]
    assert "已置顶" in answer
    assert {(r["ref"], r["action"]) for r in proposal.receipts} == set(changes)
    assert all(
        r["receipt_ref"] and r["status"] == "completed" for r in proposal.receipts
    )


def test_partial_proposal_never_changes_excluded_or_unrelated_projects():
    person = Person()
    message = "把申请置顶，申请培训别动，报价不做高优先级，其他保持不变"
    proposal = propose(
        person, message, ("P1", "pin"), ("P2", "pin"), ("P3", "lower"), ("P4", "lower")
    )
    answer = proposal.apply(person, message)
    assert person.saves == [{"A": "pin", "C": "lower"}]
    assert "申请培训" in answer and "能力调研" in answer and "未调整" in answer
    assert {r["ref"] for r in proposal.receipts if r["status"] == "completed"} == {
        "P1",
        "P3",
    }
    assert len(proposal.receipts) == 4


def test_reset_and_noop_are_distinct():
    person = Person()
    person.saved.update(project_marks={"A": "pin", "B": "lower"})
    message = "把 A 置顶，申请培训恢复自动排序"
    proposal = propose(person, message, ("P1", "pin"), ("P2", "reset"))
    answer = proposal.apply(person, message)
    assert person.saves == [{"A": "pin"}]
    assert "无需" in answer
    assert {r["ref"]: r["status"] for r in proposal.receipts} == {
        "P1": "unchanged",
        "P2": "completed",
    }
    again = propose(person, message, ("P1", "pin"), ("P2", "reset"))
    assert "无需" in again.apply(person, message)
    assert len(person.saves) == 1
    assert all(r["status"] == "unchanged" for r in again.receipts)


def test_omitted_goal_is_reported_without_inventing_a_proposal():
    person = Person()
    message = "把申请置顶，报价降级"
    proposal = propose(person, message, ("P1", "pin"))
    assert "未调整：日常报价" in proposal.apply(person, message)
    assert person.saves == [{"A": "pin"}]
    missing = next(row for row in proposal.receipts if row["ref"] == "P3")
    assert missing["reason"] == "priority_not_proposed"
    assert missing["status"] == "needs_confirmation"


@pytest.mark.parametrize(
    "message",
    [
        "只改能力调研和申请培训这两项：前者置顶，后者不做高优。",
        "麻烦将能力调研排到第一位，并把申请培训调成低优先级。",
        "可以帮我置顶项目“能力调研”、下调申请培训的优先级吗？",
        "申请培训不要高优先级，能力调研放在顶部。别动申请和报价。",
    ],
)
def test_rank_grammar_preserves_independent_objects_and_order(message):
    person = Person()
    proposal = propose(person, message, ("P2", "lower"), ("P4", "pin"))
    proposal.apply(person, message)
    assert person.saves == [{"D": "pin", "B": "lower"}]


def test_receipts_bind_the_durable_identity_even_when_turn_refs_are_reused():
    digests = set()
    for gid in ("one", "two"):
        person = Person()
        person.projects[0]["id"] = gid
        message = "把申请置顶"
        proposal = propose(person, message, ("P1", "pin"))
        proposal.run_id = "same-request"
        proposal.apply(person, message)
        digests.add(proposal.receipts[0]["binding_digest"])
    assert len(digests) == 2


@pytest.mark.parametrize(
    "field", ["account", "version", "rename", "remove", "ambiguous"]
)
def test_stale_or_ambiguous_project_has_no_effect(field):
    person = Person()
    message = "把申请置顶"
    if field == "ambiguous":
        person.projects[1]["name"] = "申请"
    proposal = propose(person, message, ("P1", "pin"))
    if field == "account":
        person.account = "other"
    elif field == "version":
        person.saved["version"] += 1
    elif field == "rename":
        person.projects[0]["name"] = "申请变更"
    elif field == "remove":
        person.projects.pop(0)
    if field in {"account", "version"}:
        with pytest.raises(ScreeningError, match="personal_changed"):
            proposal.apply(person, message)
    else:
        assert "未修改" in proposal.apply(person, message)
    assert not person.saves


def test_lost_save_acknowledgement_cannot_be_reported_completed():
    person = Person()
    message = "把申请置顶"
    proposal = propose(person, message, ("P1", "pin"))

    def lost_ack(key, state):
        raise TimeoutError()

    person.save = lost_ack
    with pytest.raises(TimeoutError):
        proposal.apply(person, message)
    assert [row["status"] for row in proposal.receipts] == ["unknown"]
