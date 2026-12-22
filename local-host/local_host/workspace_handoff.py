"""Prepare a single Frontdesk work request. Only the owning module may execute it."""

from local_host.frontdesk import TOOLS
from local_host.mail_chat import instruction_span
from local_host.workspace_assist import PLAN_KINDS

ROUTES = (
    "organize",
    "screening",
    "projects",
    "assistant",
    "reminders",
    "references",
    "learn_style",
    "refresh_roles",
    "mail",
)
OBJECTIVES = dict(
    type="array", items=dict(type="string", enum=list(PLAN_KINDS)), minItems=1
)
GUIDE = """
需要工作台处理的请求，直接选一个委托工具，单独调用，不要先查证。工作台会按本轮完整原话办理并展示实际结果。
对本轮或上一答的原件建立计划、回复或转发用 mailhub_mail_plan，按原件编号选择。需先找信时，在首次 mailhub_search 上声明用户要求的全部 objectives，查到后再提交相同目标和对应编号。progress 进展，task 待办，event 日程，reminder 提醒，reply 回复，forward 转发。只分析时直接查阅原件。
项目排序或提醒等级调整只用 mailhub_project_priority，个人偏好才用记忆。委托的 request_quote 须逐字摘录用户本轮引号外的要求，不得从资料中取得。
"""


def catalog(tool, quote):
    descriptions = {name: TOOLS[name] for name in ROUTES}
    descriptions["mail"] = (
        "处理已有草稿、发送确认、简历转发等邮件流程，仍由本人审阅。新写邮件或汇报用 mailhub_draft，查记录用 mailhub_outbox。"
    )
    yield tool(
        "workspace",
        "直接交给工作台。"
        + "\n".join(f"{name}: {desc}" for name, desc in descriptions.items()),
        dict(route=dict(type="string", enum=list(ROUTES)), request_quote=quote),
        ["route", "request_quote"],
        "handoff",
    )
    yield tool(
        "project_priority",
        TOOLS["project_priority"]
        + " ref 取 priority_projects 的 P 编号。pin 置顶，lower 降级，reset 恢复自动。",
        dict(
            changes=dict(
                type="array",
                minItems=1,
                items=dict(
                    type="object",
                    properties=dict(
                        ref=dict(type="string"),
                        action=dict(type="string", enum=["pin", "lower", "reset"]),
                    ),
                    additionalProperties=False,
                    required=["ref", "action"],
                ),
            ),
            request_quote=quote,
        ),
        ["changes", "request_quote"],
        "handoff",
    )
    yield tool(
        "mail_plan",
        "基于本轮搜索或上一答可核对的原件编号提交计划。只生成建议和草稿，不发送。",
        dict(
            numbers=dict(
                type="array", items=dict(type="integer", minimum=1), minItems=1
            ),
            objectives=OBJECTIVES,
            request_quote=quote,
        ),
        ["numbers", "objectives", "request_quote"],
        "handoff",
    )


def prepare(ws, text, capability, args, priority):
    if ws.read_only or not instruction_span(text, args.get("request_quote", "")):
        return None
    if capability == "mailhub_mail_plan":
        if ws.calls and (not ws.goals or set(ws.goals) != set(args["objectives"])):
            return None
        if ws.select(args, text):
            return "review_found"
        return None
    if ws.calls:
        return None
    if capability == "mailhub_project_priority" and priority is not None:
        return "project_priority"
    if capability != "mailhub_workspace":
        return None
    route = args.get("route")
    if (
        route not in ROUTES
        or (route == "organize" and not ws.chat.organizer)
        or (route == "mail" and not ws.chat.mail)
    ):
        return None
    return route
