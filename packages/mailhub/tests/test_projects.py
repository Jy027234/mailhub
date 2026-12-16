from datetime import date

import pytest

from mailhub.projects import AUTH_SECRET, SENSITIVE, validate_changes


@pytest.mark.parametrize(
    ("source", "quote"),
    [
        ("尚未验收", "尚未验收"),
        ("并非验收已通过", "验收已通过"),
        ("请确认验收已通过？", "验收已通过"),
        ("若验收已通过，请回传。", "验收已通过"),
        ("如已完成验收请告知", "已完成验收"),
        ("预计验收通过后办理", "验收通过"),
        ("验收已通过吗", "验收已通过"),
        ("It hasn't been completed.", "completed"),
        ("If the work is completed, let us know.", "work is completed"),
        ("Work will be completed tomorrow.", "completed"),
        ("已验收但未通过", "已验收"),
        ("已完成80%", "已完成"),
        ("似乎验收已通过", "验收已通过"),
    ],
)
def test_done_requires_an_affirmative_statement(source: str, quote: str) -> None:
    change = {
        "topic": "验收",
        "kind": "done",
        "quote": quote,
        "summary": "验收已通过",
        "due": "2030-12-31",
    }
    assert validate_changes({"changes": [change]}, [source]) == []


@pytest.mark.parametrize("quote", ["验收已按计划完成", "验收完成", "Test passed on May 2, 2026."])
def test_confirmed_completion(quote: str) -> None:
    change = {"topic": "验收", "kind": "done", "summary": quote, "quote": quote}
    assert validate_changes({"changes": [change]}, [quote])[0]["kind"] == "done"


def test_isolate_missing_and_unconfirmed_evidence_without_losing_valid_siblings() -> None:
    done = {"topic": "验收", "kind": "done", "summary": "验收已通过", "quote": "已通过验收"}
    result = {
        "changes": [
            dict(done, quote="尚未验收"),
            dict(done, quote="原文不存在"),
            done,
            done,
        ]
    }
    issues: list[str] = []
    changes = validate_changes(result, ["尚未验收", "是否收到？已通过验收。"], issues=issues)
    assert changes == [dict(done, source_part=1, owner="", due=None)]
    assert issues == ["project_completion_unconfirmed", "project_evidence_missing"]
    with pytest.raises(ValueError, match="project_evidence_missing"):
        validate_changes({"changes": [done]}, ["附件无正文"])


@pytest.mark.parametrize(
    ("quote", "supported"),
    [
        ("客户确认2026年12月18日验收", True),
        ("客户确认2026-12-18验收", True),
        ("Delivery by Dec 18, 2026", True),
        ("客户确认12月18日验收", True),
        ("客户确认18日验收", True),
        ("客户确认交付", False),
        ("客户确认18日内交付", False),
        ("客户确认2027年12月18日验收", False),
        ("客户确认2026-12-19验收", False),
        ("客户确认11月18日验收", False),
    ],
)
def test_due_requires_quote_and_reproducible_date(quote: str, supported: bool) -> None:
    due = "2026-12-18"
    change = {"topic": "验收", "kind": "plan", "summary": f"{due} 交付", "quote": quote, "due": due}
    result = {"changes": [change]}
    [item] = validate_changes(result, [quote, due], sent=date(2026, 12, 15))
    assert item["due"] == (due if supported else None)
    assert item["summary"] == (change["summary"] if supported else quote)


def test_partial_date_cannot_supply_a_year_without_message_date() -> None:
    change = {"topic": "验收", "kind": "plan", "summary": "交付", "quote": "1月2日交付"}
    result = {"changes": [dict(change, due="2027-01-02")]}
    assert validate_changes(result, ["1月2日交付"])[0]["due"] is None
    [item] = validate_changes(result, ["1月2日交付"], sent=date(2026, 12, 30))
    assert item["due"] == "2027-01-02"


@pytest.mark.parametrize("quote", ["12月18日", "18日", "18日交付"])
def test_excerpt_cannot_omit_a_conflicting_year(quote: str) -> None:
    change = {"topic": "验收", "kind": "plan", "summary": "交付", "quote": quote}
    result = {"changes": [dict(change, due="2026-12-18")]}
    [item] = validate_changes(result, ["2027年12月18日交付"], sent=date(2026, 12, 15))
    assert item["due"] is None


@pytest.mark.parametrize(
    "phrase", ["登录验证", "动态密码", "授权码", "One-Time Passcode", "Security Code"]
)
def test_auth_secrets_also_exclude_sensitive_project_mail(phrase: str) -> None:
    assert AUTH_SECRET.search(phrase) and SENSITIVE.search(phrase)
    assert not AUTH_SECRET.search("简历") and SENSITIVE.search("简历")
