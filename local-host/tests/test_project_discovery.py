from typing import Any
from unittest.mock import Mock

import pytest

from local_host.project_discovery import apply_update, validate
from local_host.project_tracking import ProjectTracker


def ingest(
    groups: list[dict[str, Any]], day: int, quote: str, **todo: Any
) -> dict[str, Any]:
    result = validate(
        dict(
            decision="new" if not groups else "existing",
            name="工装",
            project=groups[0]["id"] if groups else "",
            status=quote,
            summary=quote,
            quote=quote,
            todos=[dict(quote=quote, **todo)] if todo else [],
        ),
        [quote],
    )
    source = {"id": str(day), "at": f"2026-12-{day:02}"}
    assert apply_update(groups, result, source, set())
    return groups[0]


@pytest.mark.parametrize("order", [(10, 16), (16, 10)])
def test_backfill_preserves_review_and_quotation_on_replay(
    order: tuple[int, ...],
) -> None:
    groups: list[dict[str, Any]] = []
    review = "评审意见整理中"
    request = "请在2026年12月20日前报价"
    for day in order * 2:
        if day == 10:
            ingest(groups, day, request, text="报价", due="2026-12-20")
        else:
            ingest(groups, day, review)
    (group,) = groups
    assert group["status"] == group["summary"] == review
    assert group["latest"] == group["last_at"] == "2026-12-16"
    assert [s["id"] for s in group["sources"]] == ["16", "10"]
    (item,) = group["tasks"]
    assert not item["done"] and item["due"] == "2026-12-20"
    assert item["source"] == item["date_source"] == "10"
    assert item["quote"] == request


@pytest.mark.parametrize("order", [(10, 12, 16), (16, 10, 12), (16, 12, 10)])
def test_completion_is_matched_to_task_independently_of_review(
    order: tuple[int, ...],
) -> None:
    groups: list[dict[str, Any]] = []
    for day in order:
        if day == 10:
            ingest(groups, day, "请在5日内报价", text="报价")
        elif day == 12:
            ingest(groups, day, "报价已发送", text="报价", done=True)
        else:
            ingest(groups, day, "请准备评审材料", text="准备评审材料")
    tasks = groups[0]["tasks"]
    assert [t["text"] for t in tasks if not t["done"]] == ["准备评审材料"]
    (closed,) = [t for t in tasks if t["done"]]
    assert closed["source"] == "10" and closed["closed_by"] == "12"
    assert closed["completion"] == "报价已发送"


@pytest.mark.parametrize(
    "quote", ["如已发送报价请告知", "报价并未完成", "报价是否已发送？"]
)
def test_uncertain_completion_does_not_suppress_backfill(quote: str) -> None:
    groups: list[dict[str, Any]] = []
    ingest(groups, 16, quote, text="报价", done=True)
    group = ingest(groups, 10, "请报价", text="报价")
    (item,) = group["tasks"]
    assert not item["done"]


def test_completion_cannot_drop_conditional_context() -> None:
    quote = "报价已发送"
    result = validate(
        dict(
            decision="existing",
            project="abc",
            status="核对中",
            summary="核实报价",
            quote=quote,
            todos=[dict(text="报价", quote=quote, done=True)],
        ),
        ["如果报价已发送，请提供回执。"],
    )
    assert not result.todos


@pytest.mark.parametrize("done", [True, False])
def test_backfill_preserves_newer_evidence_and_manual_edits(done: bool) -> None:
    groups: list[dict[str, Any]] = []
    group = ingest(groups, 16, "请重新报价", text="报价")
    (item,) = group["tasks"]
    item.update(manual_date=True, due="2026-12-24", done=done)
    original = item.copy()
    ingest(groups, 10, "请在5日内报价", id=item["id"], text="旧报价")
    ingest(groups, 12, "报价已发送", text="报价", done=True)
    assert group["tasks"] == [original]


def test_manual_reopen_blocks_backfill_but_allows_fresh_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    groups: list[dict[str, Any]] = []
    group = ingest(groups, 10, "请报价", text="报价")
    ingest(groups, 11, "报价已发送", text="报价", done=True)
    workspace = Mock()
    account = dict(
        email_address="user@example.org",
        imap_host="example.org",
        imap_port=993,
        credential_ref="test",
    )
    state = {"report": {"groups": groups}}
    workspace.store.config.side_effect = lambda key: (
        account if key == "account" else state
    )
    tracker = ProjectTracker(workspace)
    monkeypatch.setattr("local_host.project_tracking.now", lambda: "2026-12-15")
    tracker.edit_task(tracker.scope(), group["tasks"][0]["id"], False, None)
    ingest(groups, 12, "报价已发送", text="报价", done=True)
    assert not group["tasks"][0]["done"]
    ingest(groups, 16, "报价已发送", text="报价", done=True)
    assert group["tasks"][0]["closed_by"] == "16"
