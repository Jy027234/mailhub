"""Scheduled brief only. No mail, notification or project mutation tools."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, time, timedelta

from mailhub.projects import BUSINESS_TZ
from local_host import workday
from local_host.resume_screening import TENANT, ScreeningError, cache_key


def _observations(groups, marks):
    tasks = workday.entries(groups)
    missing = sum(not t.get("due") for _, t in tasks.values())
    estimated = sum(
        bool(t.get("due") and t.get("estimated")) for _, t in tasks.values()
    )
    pins = sum(marks.get(g["id"]) == "pin" for g in groups)
    lower = sum(marks.get(g["id"]) == "lower" for g in groups)
    return {
        "tracking": f"全部 {len(groups)} 个项目，待办 {len(tasks)} 项，无日期 {missing} 项，"
        f"估算日期 {estimated} 项。估算日期不作为承诺。",
        "priorities": f"用户置顶 {pins} 个项目，降低优先级 {lower} 个。"
        "按各项目 display_priority 展示，优先级不代表本人负责。",
    }


async def scheduled_brief(person, state):
    """Run under Personal.lock. Publish only verified results of this snapshot."""
    groups = person.groups()
    tag = workday.pending_tag(person, state, groups)
    if not tag:
        return
    try:
        from agentctl.embed.task_background import TaskOccurrence, run_task_occurrence
    except ModuleNotFoundError as exc:
        if exc.name not in {"agentctl", "agentctl.embed.task_background"}:
            raise
        return await workday.generate(person, state)

    from agentctl.embed.assist import InProcessAssist
    from agentctl import __version__
    from agentctl.embed.task_assist import TaskAssist, TaskReview
    from agentctl.embed.task_specialists import SpecialistResult, review_specialists
    from agentctl.sdk.types import LLMResponse
    from local_host.plan_check import Checkpoints

    store = person.store
    account = store.config("account")
    if not account:
        return
    actor = person.key()
    marks = state.get("project_marks", {})
    day = datetime.combine(workday.today(), time.min, BUSINESS_TZ)
    settings = person.service.model_settings("projects")
    scope = cache_key(
        "daily-v1",
        __version__,
        actor,
        account.get("credential_ref"),
        state["version"],
        tag,
        marks,
    )
    previous = state.get("brief", {})
    retry = previous.get("retry_at") if previous.get("partial") else None
    slot = actor + "/daily-task"
    saved = store.config(slot) or {}
    anchor = cache_key(scope, retry)
    if saved.get("anchor") != anchor:
        saved = {"anchor": anchor, "event": anchor, "children": {}}
    elif saved.get("retry_after"):
        if datetime.now(BUSINESS_TZ).timestamp() < saved["retry_after"]:
            return
        saved = {
            "anchor": anchor,
            "event": cache_key(anchor, saved["retry_after"]),
            "children": {},
        }
    event_id = saved["event"]
    event = TaskOccurrence(
        event_id,
        day.timestamp(),
        (day + timedelta(days=1)).timestamp(),
        "核对当前项目的待办和展示偏好，汇总今日工作。",
        {"brief": "生成有依据的工作摘要"},
    )

    def allowed():
        current = person.state()
        return (
            store.config("account") == account
            and actor == person.key()
            and not current["paused"]
            and not current["temporary"]
            and current["version"] == state["version"]
            and current.get("project_marks", {}) == marks
            and person.service.model_settings("analysis").ai_gateway_enabled
            and person.service.model_settings("projects") == settings
            and person.tracker.current()[1].get("tracking", {}).get("enabled") is True
            and workday.today() == day.date()
        )

    if not allowed():
        return
    evidence = _observations(groups, marks)
    plan = dict(
        schema_version="agentctl.native_child_plan.v1",
        plan_key=event_id,
        max_concurrency=2,
        tasks=[
            dict(
                task_key=key,
                objective=objective,
                resource_ref=dict(
                    source_id=key, version="v1", snapshot_digest="sha256:" + scope
                ),
                capability_ids=[key + ".read"],
                budget_tokens=300,
                max_iterations=1,
            )
            for key, objective in (
                ("tracking", "核对未完成项与日期"),
                ("priorities", "核对用户展示偏好"),
            )
        ],
    )

    async def prepare(step):
        async def lookup(key):
            row = saved["children"].get(key)
            if not row or row["stage"] != step.stage_id or saved["plan"] != plan:
                raise PermissionError("daily_readback_mismatch")
            return SpecialistResult(**row["result"])

        async def run(req):
            req.guard()
            key = req.child_run_id
            if key not in saved["children"]:
                fact = evidence[req.task["task_key"]]
                result = SpecialistResult(
                    key, req.plan_digest, "completed", fact, cache_key(key, fact)
                )
                saved["children"][key] = dict(stage=req.stage_id, result=asdict(result))
                store.set_config(slot, saved)
            return await lookup(key)

        return await review_specialists(
            step,
            plan=plan,
            run=run,
            lookup=lookup,
            authorize=lambda stage, task: (
                stage == step.stage_id and task in plan["tasks"] and allowed()
            ),
        )

    candidate = dict(state)

    async def collect(progress):
        # Existing bounded batch/merge calls have their own model budgets.
        # Do not put project text or the full brief in the SDK checkpoint.
        rows = progress["observations"]
        facts = json.loads(rows[-1]["feedback"])["specialist_observations"]
        if facts != evidence or workday.version(person, person.groups()) != tag:
            raise ScreeningError("personal_changed")
        await workday.generate(
            person,
            candidate,
            observations=facts,
            authorized=lambda: allowed() and authorized(event_id, saved["grant"]),
        )
        return {}

    async def gateway(**kwargs):
        # Adapt the structured model output, without a second free-form planner.
        return LLMResponse(
            content=json.dumps(dict(mode="answer", message=candidate["brief"]["today"]))
        )

    def valid(brief):
        ids = [p["id"] for p in brief["order"]]
        all_ids = workday.entries(groups).keys()
        return (
            brief["tag"] == tag
            and brief["project_marks"] == marks
            and len(ids) == len(set(ids))
            and set(ids) <= all_ids
            and (brief["partial"] or set(ids) == all_ids)
            and workday.version(person, person.groups()) == tag
        )

    async def review(step):
        step.guard()
        if (
            not step.readback
            and step.decision["mode"] == "answer"
            and valid(candidate["brief"])
        ):
            saved["brief"] = candidate["brief"]
            store.set_config(slot, saved)
        brief = (store.config(slot) or {}).get("brief")
        if not brief or not valid(brief):
            return TaskReview("unknown")
        ref = cache_key(event_id, brief)
        return TaskReview(
            "verified",
            "已核对摘要覆盖范围。",
            receipt_ref=ref,
            receipts={"brief": dict(status="completed", receipt_ref=ref)},
        )

    planner = InProcessAssist(
        catalog=lambda _: [],
        gateway=gateway,
        tenant_id=TENANT,
        actor_user_id=actor,
        grants=(),
        max_model_calls=1,
    )
    ports = TaskAssist(
        planner,
        scope,
        allowed,
        review,
        store=Checkpoints(store),
        prepare=prepare,
        live_context=collect,
        max_stages=2,
        timeout_seconds=600,
        ttl_seconds=86400,
    )
    if "grant" not in saved:
        saved.update(grant=event.binding(ports), plan=plan)
        store.set_config(slot, saved)

    def authorized(key, digest):
        row = store.config(slot) or {}
        return row.get("event") == key and row.get("grant") == digest

    result = await run_task_occurrence(ports, event, authorize=authorized)
    # Only a terminal, interrupted read can schedule a later attempt. Never
    # release an unknown stage, an approval or an explicit cancellation.
    if (
        result["status"] == "blocked"
        and result["reason"] in {"deadline", "interrupted"}
        and not result["receipts"]
        and allowed()
        and authorized(event_id, saved["grant"])
    ):
        saved["retry_after"] = (
            datetime.now(BUSINESS_TZ) + timedelta(minutes=10)
        ).timestamp()
        store.set_config(slot, saved)
    if result["status"] in {"pending", "unknown"}:
        result = await run_task_occurrence(
            ports, event, authorize=authorized, expected_revision=result["revision"]
        )
    brief = (store.config(slot) or {}).get("brief")
    if (
        result["status"] == "completed"
        and brief
        and valid(brief)
        and allowed()
        and result["receipts"]["brief"]["receipt_ref"] == cache_key(event_id, brief)
    ):
        state["brief"] = brief
    else:
        raise ScreeningError("model_gateway_invalid_json")
    return result
