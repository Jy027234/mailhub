"""Durable readback of a selected-mail plan. No business write ports."""

from __future__ import annotations

from agentctl.embed import connect
from agentctl.embed.assist import InProcessAssist
from agentctl.embed.task_assist import TaskAssist, TaskReview
from agentctl.frontdesk.compact_catalog import CompactCatalogPolicy

from local_host import frontdesk
from local_host._assist_recovery import session_binding
from local_host.mail_outbox import MailOutboxError
from local_host.resume_screening import ScreeningError, TENANT, cache_key


class Checkpoints:
    """The SDK supplies an opaque, identity-scoped key and a CAS revision."""

    def __init__(self, store):
        self.store = store

    def load(self, key):
        return self.store.config("plan-check:" + key)

    def save(self, key, expected_revision, state):
        key = "plan-check:" + key
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM screening_config WHERE key=?", (key,)
            ).fetchone()
            current = self.store.decode(row[0])["revision"] if row else 0
            if current != expected_revision or state["revision"] != current + 1:
                return False
            db.execute(
                "INSERT OR REPLACE INTO screening_config VALUES (?,?)",
                (key, self.store.encode(state)),
            )
            return True


LABELS = {"task": "原件待办", "reply": "回复草稿", "forward": "转发草稿"}


def _verify(chat, entry, goal):
    """Resolve IDs from the original product receipt, never from model arguments."""
    report = entry["goal_report"]
    receipt = report["receipts"].get(goal, {})
    status = receipt.get("status")
    if status == "needs_confirmation":
        return TaskReview("needs_confirmation")
    if status in {"dismissed", "failed"}:
        return TaskReview("blocked")
    if status not in {"completed", "unchanged"}:
        return TaskReview("unknown")
    ref = receipt["receipt_ref"]
    if goal == "task":
        steps = [
            s for s in entry["steps"] if s["kind"] == "task" and not s.get("remind")
        ]
        _, state = chat.projects.tracker.current()
        groups = state.get("report", {}).get("groups", [])
        if not steps or ref.split(",") != [s.get("applied_ref") for s in steps]:
            return TaskReview("unknown")
        for step in steps:
            if not any(
                t["id"] == step["applied_ref"] and t["text"] == step["text"]
                for group in groups
                if group["name"].casefold() == step["project"].casefold()
                for t in group["tasks"]
            ):
                return TaskReview("unknown")
    else:
        if ref != report.get("draft_attempt", {}).get("id"):
            return TaskReview("unknown")
        try:
            record = chat.mail.outbox.get(ref)
        except MailOutboxError:
            return TaskReview("unknown")
        if record["kind"] != goal or record["status"] != "draft":
            return TaskReview("unknown")
    # Only share an opaque receipt, not the outbox ID or mail content.
    token = cache_key(report["run_id"], goal, ref)
    return TaskReview(
        "verified",
        LABELS[goal] + "已核实。",
        receipt_ref=token,
        receipts={goal: {"status": status, "receipt_ref": token}},
    )


async def check_plan(
    chat, message_id, request_id, *, operation="start", text="", revision=None
):
    """Follow up on existing receipts. Approval stays on the original plan."""
    store = chat.service.store
    account = store.config("account")
    settings = chat.service.model_settings("chat")
    if not (
        account and chat.personal and chat.projects and settings.ai_gateway_enabled
    ):
        raise ScreeningError("chat_action_invalid")

    def current():
        if (
            account != store.config("account")
            or settings != chat.service.model_settings("chat")
            or chat.personal.state()["temporary"]
        ):
            return None
        thread = chat._load_state()
        entry = next((m for m in chat.history() if m["id"] == message_id), None)
        report = (entry or {}).get("goal_report")
        if not report or report["session"] != session_binding(
            account, thread, chat.recall_after()
        ):
            return None
        return entry

    entry = current()
    if not entry:
        raise ScreeningError("mail_selection_changed")
    report = entry["goal_report"]
    goals = {g: LABELS[g] for g in report["goals"] if g in LABELS}
    if not goals or len(goals) != len(report["goals"]):
        raise ScreeningError("chat_action_invalid")
    binding = cache_key(
        report["session"],
        report["run_id"],
        report["source"],
        message_id,
        account.get("credential_ref"),
        list(goals),
    )

    def check():
        live = current()
        return bool(
            live
            and all(
                live["goal_report"][field] == report[field]
                for field in ("run_id", "source", "goals")
            )
        )

    async def review(step):
        step.guard()
        items = step.decision["invocations"]
        if len(items) != 1 or items[0]["capability_id"] != "mailhub.verify_plan":
            return TaskReview("blocked")
        args = items[0]["validated_arguments"]
        goal = args.get("goal")
        if (
            set(args) != {"goal"}
            or not isinstance(goal, str)
            or goal not in step.progress["remaining"]
            or goal not in goals
        ):
            return TaskReview("blocked")
        live = current()
        if not live:
            return TaskReview("blocked")
        return _verify(chat, live, goal)

    capability = dict(
        capability_id="mailhub.verify_plan",
        owner="mailhub",
        kind="tool",
        title="核对原计划的一项回执",
        description="只读核实一项目标的本地记录。仅选择未核实的目标。",
        version="1.0.0",
        side_effect_class="none",
        required_scopes=["workspace.read"],
        input_schema={
            "type": "object",
            "required": ["goal"],
            "additionalProperties": False,
            "properties": {"goal": {"type": "string", "enum": list(goals)}},
        },
        availability={"status": "verified"},
    )

    async def gateway(*, messages, max_tokens, **kwargs):
        return await frontdesk._request_chat_model(
            base_url=settings.ai_gateway_url,
            api_key=settings.ai_gateway_api_key,
            delegate=settings.model_delegate,
            model=settings.ai_gateway_model,
            max_tokens=max_tokens,
            json_mode=True,
            timeout=65,
            system_prompt=messages[0].content
            + (
                "仅核实原计划，不能更改、发送或新增。按用户指定的顺序从 task_progress.remaining "
                "选一项，用 delegate 委托 mailhub.verify_plan，arguments.goal 填该项 ID。"
                "每次只查一项，不得自行宣布成功。范围变化请澄清。返回 JSON 对象。"
            ),
            user_prompt=messages[-1].content,
        )

    ports = InProcessAssist(
        catalog=lambda tenant: [capability] if tenant == TENANT else [],
        tenant_id=TENANT,
        actor_user_id=chat.personal.key().split(":")[1],
        gateway=gateway,
        grants=["workspace.read"],
        data_sensitivity="D2",
        catalog_policy=CompactCatalogPolicy(product_id="mailhub"),
    )
    task = TaskAssist(ports, binding, check, review, store=Checkpoints(store))
    client = connect(task, mode="assist", asynchronous=True)
    try:
        if operation == "status":
            return await client.status(request_id)
        return await client.invoke(
            request_id=request_id,
            operation=operation,
            user_text=text,
            expected_revision=revision,
            goals=goals if operation == "start" else None,
        )
    finally:
        await client.close()
