"""Offline MailHub adapter probe. No mailbox, network, or persistent business state."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from local_host import frontdesk
from local_host.ai import _ModelReply
from local_host.personal import ProjectPriority


class Person:
    def __init__(self):
        self.saves = []

    def key(self):
        return "demo"

    def state(self):
        return dict(version=1, temporary=False)

    def groups(self):
        return [dict(id="demo1", name="样例申请", status="待核实")]

    def save(self, key, state):
        self.saves.append(state["project_marks"])


class Workspace:
    # Include the three read candidates, without installing any read handlers.
    calls, read_only, goals = 0, False, ()

    async def run(self, key, coordinate):
        return await coordinate(None)


def measure(text):
    tools = json.loads(text)["candidate_capabilities"]
    return dict(
        user_chars=len(text),
        candidates=len(tools),
        candidate_chars=len(json.dumps(tools, ensure_ascii=False, separators=(",", ":"))),
    )


async def probe(case, question, quote, expected_saves):
    person = Person()
    priority = ProjectPriority(person, person.state(), person.groups())
    settings = SimpleNamespace(
        ai_gateway_url="https://example.invalid",
        ai_gateway_api_key="fixture",
        ai_gateway_model="fixture",
    )
    calls = []
    compact = frontdesk.routing_prompt

    def capture(raw):
        projected = compact(raw)
        calls.append(dict(sdk=measure(raw), host=measure(projected)))
        return projected

    async def fake_model(**kwargs):
        calls[-1]["system_chars"] = len(kwargs["system_prompt"])
        # Deliberately return the same write proposal even for a read-only question.
        args = dict(quote=quote, changes=[dict(ref="P1", action="pin")])
        proposal = dict(capability_id="mailhub.project_priority", arguments=args)
        reply = dict(mode="delegate", message="调整项目。", proposed_invocations=[proposal])
        return _ModelReply(json.dumps(reply), "stop")

    with (
        patch.object(frontdesk, "_request_chat_model", fake_model),
        patch.object(frontdesk, "routing_prompt", capture),
    ):
        route, _ = await frontdesk.decide(
            settings,
            question,
            dict(priority_projects=priority.catalog),
            priority=priority.arguments,
            workspace=Workspace(),
        )
    if route == "project_priority":
        priority.apply(person, question)
    return dict(
        case=case,
        route=route,
        calls=calls,
        saves=person.saves,
        matches_target=person.saves == expected_saves,
    )


async def main():
    cases = [
        ("query_with_matching_fragment", "有哪些项目？", "项目", []),
        ("query_with_invented_quote", "有哪些项目？", "置顶", []),
        ("explicit_change", "置顶样例申请", "置顶样例申请", [{"demo1": "pin"}]),
    ]
    for case in cases:
        print(json.dumps(await probe(*case), ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
