"""Per-call Core delegation for an authenticated MailHub workspace."""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from zhiziagent_core_sdk import AsyncCoreClient, CoreSDKError, TokenContext

from local_host.ai import GatewayError

OPERATION = "model_gateway.complete"
_FIELDS = {
    "model",
    "messages",
    "temperature",
    "max_tokens",
    "response_format",
    "tools",
    "tool_choice",
}


def validate_model(model, connections):
    if model.get("mode", "openai") == "openai":
        return
    if model.get("mode") != "agentctl" or set(model) != {"mode", "base_url", "model"}:
        raise ValueError("invalid delegated model configuration")
    if not all(isinstance(value, str) and value.strip() for value in model.values()):
        raise ValueError("empty delegated model configuration")
    if len(model["model"]) > 200 or not connections:
        raise ValueError("invalid delegated model or missing tenant connections")
    url = httpx.URL(model["base_url"])
    if (
        not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or (
            url.scheme != "https"
            and not (url.scheme == "http" and url.host == "127.0.0.1")
        )
    ):
        raise ValueError("invalid Agentctl URL")
    seen = set()
    for tenant, entry in connections.items():
        if (
            not isinstance(tenant, str)
            or not tenant.strip()
            or not isinstance(entry, dict)
        ):
            raise ValueError("missing delegated tenant connection")
        for k in ("connection_id", "service_token"):
            value = entry.get(k)
            if (
                not isinstance(value, str)
                or not value
                or not value.isascii()
                or not value.isprintable()
                or " " in value
                or (k, value) in seen
            ):
                raise ValueError("invalid or reused delegated tenant connection")
            seen.add((k, value))


@dataclass(frozen=True, slots=True)
class WorkspaceModel:
    core_url: str
    agent_url: str
    model: str
    context: TokenContext = field(repr=False)
    authorized: Callable[[], Awaitable[bool]] = field(repr=False)

    async def prepare(
        self, body: dict[str, Any]
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        # The embedded ChatGateway explicitly requests a buffered result.
        # Agentctl's /complete route is always buffered.
        if body.get("stream") is False:
            body = {key: value for key, value in body.items() if key != "stream"}
        if set(body) - _FIELDS or body.get("model") != self.model:
            raise GatewayError("model_gateway_invalid_request")
        if not await self.authorized():
            raise GatewayError("model_gateway_auth_failed")
        trace = secrets.token_hex(16)
        # SDK 0.1.2 caches issued tokens per client. A single-use client forces
        # a fresh grant decision even on a second attempt with the same input.
        try:
            async with AsyncCoreClient(
                base_url=self.core_url,
                timeout_seconds=6,
                transport=httpx.AsyncHTTPTransport(trust_env=False),
            ) as core:
                token = await core.agentctl_token(self.context, trace_id=trace)
        except CoreSDKError as exc:
            code = (
                "model_gateway_auth_failed"
                if exc.status_code in {401, 403}
                else "model_gateway_unreachable"
            )
            raise GatewayError(code) from None
        if (
            not token.isascii()
            or not token.isprintable()
            or token == self.context.service_token
        ):
            raise GatewayError("model_gateway_auth_failed")
        context = {
            "tenant_id": self.context.subject_tenant_id,
            "caller_user_id": self.context.subject_user_id,
            "source_product": "mailhub",
            "product_id": "mailhub",
            "adapter_id": "mailhub-backend",
            "product_operation": OPERATION,
            "permission_scope": [OPERATION],
            "source_session_id": trace,
            "trace_id": trace,
            "data_sensitivity": "D2",
            "risk_level": "R2",
        }
        return (
            self.agent_url.rstrip("/") + "/model-gateway/complete",
            {"X-Agentctl-Key": token},
            {**body, **context, "product_context": context},
        )

    def response(self, payload: dict[str, Any]) -> dict[str, Any]:
        content, calls = payload.get("content"), payload.get("tool_calls", [])
        if not isinstance(calls, list) or not (
            isinstance(content, str) or (content is None and calls)
        ):
            raise GatewayError("model_gateway_invalid_response")
        message = {"role": "assistant", "content": content}
        if calls:
            tools = []
            for call in calls:
                if (
                    not isinstance(call, dict)
                    or not isinstance(call.get("arguments"), dict)
                    or not all(
                        isinstance(call.get(k), str) and call[k] for k in ("id", "name")
                    )
                ):
                    raise GatewayError("model_gateway_invalid_response")
                tools.append(
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["arguments"]),
                        },
                    }
                )
            message["tool_calls"] = tools
        usage = payload.get("usage") or {}
        if not isinstance(usage, dict):
            raise GatewayError("model_gateway_invalid_response")
        return {
            "choices": [
                {"message": message, "finish_reason": payload.get("finish_reason")}
            ],
            "usage": {
                "prompt_tokens": usage.get("input"),
                "completion_tokens": usage.get("output"),
            },
        }
