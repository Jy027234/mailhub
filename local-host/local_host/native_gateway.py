"""MailHub transport for the SDK's per-turn native tool gateway."""

from __future__ import annotations

from typing import Any

import httpx
from agentctl.embed.harness_gateway import ChatGateway
from agentctl.sdk.types import LLMResponse, Message

from local_host.ai import GatewayError, _chat_completion
from local_host.config import HostSettings
from local_host.model_stream import live_updates


class NativeGateway:
    def __init__(
        self,
        settings: HostSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 300,
        progress: dict | None = None,
    ) -> None:
        async def send(body: dict[str, Any]) -> dict[str, Any]:
            with live_updates(progress):
                return await _chat_completion(
                    base_url=settings.ai_gateway_url or "",
                    api_key=settings.ai_gateway_api_key,
                    delegate=settings.model_delegate,
                    request_body=body,
                    # The harness also bounds the whole turn, including all tool calls.
                    timeout=httpx.Timeout(min(65, timeout), read=timeout),
                    transport=transport,
                )

        self._gateway = (
            ChatGateway(model=settings.ai_gateway_model, send=send, temperature=0.2)
            if settings.ai_gateway_enabled
            else None
        )

    async def __call__(
        self, *, messages: list[Message], tools: list[dict[str, Any]], tool_choice: str
    ) -> LLMResponse:
        if self._gateway is None:
            raise GatewayError("model_gateway_unconfigured")
        try:
            return await self._gateway(
                messages=messages, tools=tools, tool_choice=tool_choice
            )
        except ValueError:
            raise GatewayError("model_gateway_invalid_response") from None
