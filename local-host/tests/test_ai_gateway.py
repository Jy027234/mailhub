"""Gateway boundary tests with mocked HTTP responses only."""

from __future__ import annotations

import json
import ssl
from pathlib import Path
from typing import Any

import httpx
import pytest

from local_host import ai
from local_host.config import HostSettings


def _settings(*, enabled: bool = True) -> HostSettings:
    return HostSettings(
        service_token="gateway-test-service-token-0123456789",
        encryption_secret="gateway-test-encryption-secret-0123456789",
        database_path=Path("gateway-test.db"),
        mailhub_api_url="http://127.0.0.1:8000",
        gmail_enabled=False,
        gmail_client_id="",
        gmail_client_secret="",
        gmail_redirect_uri="http://127.0.0.1:8090/oauth/gmail/callback",
        gmail_scopes=(),
        ai_gateway_url="https://gateway.example.test/v1" if enabled else None,
        ai_gateway_model="test-model" if enabled else "",
        ai_gateway_api_key="test-secret-key" if enabled else "",
    )


def _mock_network(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def record_request(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    def client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(record_request)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(ai.httpx, "AsyncClient", client_factory)
    return requests


@pytest.mark.asyncio
async def test_call_structured_model_sends_bounded_json_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert str(request.url) == ("https://gateway.example.test/v1/chat/completions")
        assert request.headers["Authorization"] == "Bearer test-secret-key"
        assert body["model"] == "test-model"
        assert body["max_tokens"] == 128
        assert body["response_format"] == {"type": "json_object"}
        assert body["messages"][0]["content"] == "Extract resume fields."
        assert (
            '"resume_text":"Ada Lovelace，测试材料"' in body["messages"][1]["content"]
        )
        assert "untrusted input data" in body["messages"][1]["content"]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"name":"Ada Lovelace"}'}}]},
        )

    _mock_network(monkeypatch, respond)
    result = await ai.call_structured_model(
        _settings(),
        system_prompt="Extract resume fields.",
        payload={"resume_text": "Ada Lovelace，测试材料"},
        max_tokens=128,
    )

    assert result == {"name": "Ada Lovelace"}


@pytest.mark.asyncio
async def test_invalid_json_retries_once_with_same_request_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "not json"}, "finish_reason": "stop"}
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": '{"name":"Ada Lovelace"}'},
                            "finish_reason": "stop",
                        }
                    ]
                },
            ),
        ]
    )
    requests = _mock_network(monkeypatch, lambda _request: next(responses))

    result = await ai.call_structured_model(
        _settings(),
        system_prompt="Extract resume fields.",
        payload={"resume_text": "Synthetic resume."},
        max_tokens=128,
    )

    assert result == {"name": "Ada Lovelace"}
    assert len(requests) == 2
    bodies = [json.loads(request.content) for request in requests]
    assert [body["max_tokens"] for body in bodies] == [128, 128]
    assert bodies[0] == bodies[1]


@pytest.mark.asyncio
async def test_two_invalid_json_responses_fail_after_exactly_two_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "not json"}, "finish_reason": "stop"}
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "still not json"},
                            "finish_reason": "stop",
                        }
                    ]
                },
            ),
        ]
    )
    requests = _mock_network(monkeypatch, lambda _request: next(responses))

    with pytest.raises(ai.GatewayError) as error:
        await ai.call_structured_model(
            _settings(),
            system_prompt="Extract resume fields.",
            payload={"resume_text": "Synthetic resume."},
            max_tokens=128,
        )

    assert error.value.code == "model_gateway_invalid_json"
    assert len(requests) == 2
    assert [json.loads(request.content)["max_tokens"] for request in requests] == [
        128,
        128,
    ]


@pytest.mark.asyncio
async def test_length_finish_retries_with_expanded_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": '{"partial":'},
                            "finish_reason": "length",
                        }
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}
                    ]
                },
            ),
        ]
    )
    requests = _mock_network(monkeypatch, lambda _request: next(responses))

    result = await ai.call_structured_model(
        _settings(),
        system_prompt="Return one JSON object.",
        payload={"input": "synthetic"},
        max_tokens=128,
    )

    assert result == {"ok": True}
    assert len(requests) == 2
    assert [json.loads(request.content)["max_tokens"] for request in requests] == [
        128,
        256,
    ]


@pytest.mark.asyncio
async def test_unknown_finish_reason_does_not_expand_or_report_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "not json"},
                            "finish_reason": "content_filter",
                        }
                    ]
                },
            ),
            httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "still not json"},
                            "finish_reason": "stop",
                        }
                    ]
                },
            ),
        ]
    )
    requests = _mock_network(monkeypatch, lambda _request: next(responses))

    with pytest.raises(ai.GatewayError) as error:
        await ai.call_structured_model(
            _settings(),
            system_prompt="Extract resume fields.",
            payload={"resume_text": "Synthetic resume."},
            max_tokens=128,
        )

    assert error.value.code == "model_gateway_invalid_json"
    assert error.value.code != "model_gateway_output_truncated"
    assert len(requests) == 2
    assert [json.loads(request.content)["max_tokens"] for request in requests] == [
        128,
        128,
    ]


@pytest.mark.asyncio
async def test_repeated_length_finish_reports_output_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(
        200,
        json={
            "choices": [
                {"message": {"content": '{"partial":'}, "finish_reason": "length"}
            ]
        },
    )
    requests = _mock_network(monkeypatch, lambda _request: response)

    with pytest.raises(ai.GatewayError) as error:
        await ai.call_structured_model(
            _settings(),
            system_prompt="Return one JSON object.",
            payload={"input": "synthetic"},
            max_tokens=4_000,
        )

    assert error.value.code == "model_gateway_output_truncated"
    assert len(requests) == 2
    assert [json.loads(request.content)["max_tokens"] for request in requests] == [
        4_000,
        6_000,
    ]


@pytest.mark.asyncio
async def test_call_structured_model_rejects_oversized_inputs_without_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _mock_network(
        monkeypatch,
        lambda _request: httpx.Response(200, json={"choices": []}),
    )

    with pytest.raises(RuntimeError, match="model_gateway_payload_too_large"):
        await ai.call_structured_model(
            _settings(),
            system_prompt="Extract resume fields.",
            payload={"resume_text": "x" * 25_000},
        )
    with pytest.raises(RuntimeError, match="model_gateway_invalid_max_tokens"):
        await ai.call_structured_model(
            _settings(),
            system_prompt="Extract resume fields.",
            payload={"resume_text": "short"},
            max_tokens=ai._STRUCTURED_MAX_TOKENS + 1,
        )

    assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (401, {"error": {"message": "unauthorized"}}, "model_gateway_auth_failed"),
        (
            403,
            {"error": {"message": "forbidden"}},
            "model_gateway_auth_failed",
        ),
        (
            404,
            {"error": {"code": "model_not_found", "message": "private detail"}},
            "model_gateway_model_invalid",
        ),
        (
            404,
            {"error": {"message": "route missing"}},
            "model_gateway_endpoint_not_found",
        ),
        (429, {"error": {"message": "rate limited"}}, "model_gateway_rate_limited"),
        (503, {"error": {"message": "temporary outage"}}, "model_gateway_server_error"),
    ],
)
async def test_gateway_http_errors_have_stable_codes(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: dict[str, Any],
    expected_code: str,
) -> None:
    requests = _mock_network(
        monkeypatch, lambda _request: httpx.Response(status, json=body)
    )

    with pytest.raises(RuntimeError) as error:
        await ai.call_structured_model(
            _settings(),
            system_prompt="Extract resume fields.",
            payload={"resume_text": "Synthetic text"},
        )

    assert str(error.value) == expected_code
    assert isinstance(error.value, ai.GatewayError)
    assert error.value.code == expected_code
    assert "private detail" not in str(error.value)
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exception_factory", "expected_code"),
    [
        (
            lambda request: httpx.ConnectTimeout("test timeout", request=request),
            "model_gateway_timeout",
        ),
        (
            lambda request: httpx.ConnectError("test unreachable", request=request),
            "model_gateway_unreachable",
        ),
        (
            lambda request: _tls_connect_error(request),
            "model_gateway_tls_error",
        ),
    ],
)
async def test_gateway_transport_errors_have_stable_codes(
    monkeypatch: pytest.MonkeyPatch,
    exception_factory: Any,
    expected_code: str,
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise exception_factory(request)

    requests = _mock_network(monkeypatch, fail)

    with pytest.raises(RuntimeError) as error:
        await ai.call_structured_model(
            _settings(),
            system_prompt="Extract resume fields.",
            payload={"resume_text": "Synthetic text"},
        )

    assert str(error.value) == expected_code
    assert len(requests) == 1


def _tls_connect_error(request: httpx.Request) -> httpx.ConnectError:
    try:
        raise ssl.SSLError("synthetic TLS failure")
    except ssl.SSLError as cause:
        try:
            raise httpx.ConnectError("connection failed", request=request) from cause
        except httpx.ConnectError as error:
            return error


@pytest.mark.asyncio
async def test_gateway_health_uses_only_synthetic_health_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "test-model"
        assert body["max_tokens"] == 128
        assert "health_check" in body["messages"][1]["content"]
        assert "reply_ok_true" in body["messages"][1]["content"]
        assert "mail" not in body["messages"][1]["content"]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ok":true}'}}]},
        )

    requests = _mock_network(monkeypatch, respond)

    assert await ai.gateway_health(_settings()) == {
        "status": "ready",
        "model": "test-model",
        "code": "model_gateway_ready",
    }
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_gateway_health_reports_unconfigured_without_network() -> None:
    assert await ai.gateway_health(_settings(enabled=False)) == {
        "status": "unconfigured",
        "model": None,
        "code": "model_gateway_unconfigured",
    }


@pytest.mark.asyncio
async def test_call_chat_model_keeps_existing_signature_and_returns_text() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "response_format" not in body
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "synthetic reply"},
                        "finish_reason": "length",
                    }
                ]
            },
        )

    transport = httpx.MockTransport(respond)

    reply = await ai.call_chat_model(
        base_url="https://gateway.example.test/v1",
        api_key="test-secret-key",
        model="test-model",
        system_prompt="Return text.",
        user_prompt="Synthetic probe.",
        transport=transport,
    )

    assert reply == "synthetic reply"
