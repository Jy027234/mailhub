"""Synthetic native tool calls through the actual embedded driver, no network."""

import json

import httpx
import pytest
from test_ai_gateway import _settings

from local_host.ai import GatewayError, _call_structured_model

pytest.importorskip("agentctl.embed.harness")
from agentctl.embed import connect
from agentctl.embed.harness import NativeHarness, SQLiteThreadStore
from agentctl.sdk.host import HostIdentity
from agentctl.sdk.types import Message

from local_host.native_gateway import NativeGateway


def _event(delta, finish=None):
    return (
        "data: "
        + json.dumps(
            dict(choices=[dict(delta=delta, finish_reason=finish)]), ensure_ascii=False
        )
        + "\r\n\r\n"
    ).encode()


@pytest.mark.asyncio
async def test_live_native_frames_tool_arguments_reasoning_and_usage():
    progress = {}
    requests = []

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": heartbeat\n\n"
            if len(requests) == 1:
                yield _event({"reasoning_content": "volatile"})
                assert not progress
                yield _event(
                    {
                        "tool_calls": [
                            dict(
                                index=0,
                                id="r1",
                                type="function",
                                function=dict(name="read_mail", arguments='{"key":"'),
                            )
                        ]
                    }
                )
                yield _event(
                    {
                        "tool_calls": [
                            dict(index=0, type=None, function=dict(arguments='m1"}'))
                        ]
                    }
                )
                yield _event({}, "tool_calls")
            else:
                frame = _event({"content": "核对"})
                cut = frame.index("核".encode()) + 1
                yield frame[:cut]
                yield frame[cut:]
                assert progress == {"generated": 2}
                yield _event({}, "stop")
            yield _event({}, None)
            yield b'data: {"choices":[],"usage":{"prompt_tokens":21,"completion_tokens":16}}\n\ndata: [DONE]\n\n'

    def send(request):
        requests.append(json.loads(request.content))
        assert (
            requests[-1]["stream"] and requests[-1]["stream_options"]["include_usage"]
        )
        return httpx.Response(
            200,
            stream=Chunks(),
            headers={"content-type": "text/event-stream; charset=utf-8"},
        )

    gateway = NativeGateway(
        _settings(), progress=progress, transport=httpx.MockTransport(send)
    )
    messages = [Message("user", "test")]
    first = await gateway(messages=messages, tools=[], tool_choice="none")
    assert first.tool_calls[0].arguments == {"key": "m1"}
    assert first.usage_input_tokens == 21 and first.usage_output_tokens == 16
    assert not progress
    messages += [
        Message(
            "assistant",
            "",
            metadata=dict(
                tool_calls=[dict(id="r1", name="read_mail", arguments={"key": "m1"})]
            ),
        ),
        Message("tool", "{}", tool_call_id="r1"),
    ]
    last = await gateway(messages=messages, tools=[], tool_choice="none")
    assert requests[-1]["messages"][1]["reasoning_content"] == "volatile"
    assert last.content == "核对" and not progress


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "end", [b"", b"data: [DONE]\n\n", _event({}, "tool_calls"), b"data: broken\n\n"]
)
async def test_incomplete_proposal_never_returned_or_retried(end):
    wire = []

    def send(request):
        wire.append(request)
        start = _event(
            {
                "tool_calls": [
                    dict(index=0, id="r1", function=dict(name="draft", arguments="{}"))
                ]
            }
        )
        return httpx.Response(
            200, content=start + end, headers={"content-type": "text/event-stream"}
        )

    gateway = NativeGateway(
        _settings(), progress={}, transport=httpx.MockTransport(send)
    )
    with pytest.raises(GatewayError, match="model_gateway_invalid_response"):
        await gateway(messages=[Message("user", "test")], tools=[], tool_choice="none")
    assert len(wire) == 1


def test_only_provisional_body_is_visible_and_never_persisted():
    from local_host.model_stream import CompletionStream, live_updates

    progress = {}
    with live_updates(progress, writer=True):
        stream = CompletionStream(progress, True)
        stream.feed(_event({"reasoning_content": "private"}))
        assert not progress
        stream.feed(
            _event(
                {
                    "content": '{"action":"draft","subject":"proposal","body_text":"临时正文'
                }
            )
        )
        assert progress == {"draft_preview": "临时正文"}
    assert not progress


@pytest.mark.asyncio
async def test_native_tool_loop(tmp_path):
    wire = []

    def respond(request):
        wire.append(json.loads(request.content))
        assert request.extensions["timeout"] == dict(
            read=300, connect=65, write=65, pool=65
        )
        assert request.headers["Authorization"] == "Bearer test-secret-key"
        message = {"role": "assistant", "content": "已核对"}
        if len(wire) == 1:
            message.update(
                content=None,
                reasoning_content="volatile-only",
                tool_calls=[
                    {
                        "type": "function",
                        "id": "r1",
                        "function": {"name": "read_mail", "arguments": '{"key":"m1"}'},
                    }
                ],
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": message,
                        "finish_reason": "tool_calls" if len(wire) == 1 else "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 40,
                    "completion_tokens": 5,
                    "prompt_tokens_details": {"cached_tokens": 12},
                },
            },
        )

    nested = []

    def summarize(request):
        nested.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": '{"count":1}'},
                        "finish_reason": "length" if len(nested) == 1 else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 8, "completion_tokens": 3},
            },
        )

    async def read(req):
        assert req["arguments"] == {"key": "m1"}
        summary = await _call_structured_model(
            _settings(),
            system_prompt="统计",
            payload=req["arguments"],
            max_tokens=128,
            transport=httpx.MockTransport(summarize),
        )
        return {"status": "succeeded", "output": summary}

    gateway = NativeGateway(_settings(), transport=httpx.MockTransport(respond))
    row = dict(
        capability_id="read_mail",
        description="读取示例邮件",
        version="1.0.0",
        required_scopes=["mail.read"],
        risk_level="R1",
        side_effect_class="none",
        confirmation_policy="none",
        input_schema=dict(
            type="object",
            properties={"key": {"type": "string"}},
            required=["key"],
            additionalProperties=False,
        ),
    )
    ports = NativeHarness(
        identity=HostIdentity("local", "test", "mailhub"),
        binding="test",
        check=lambda: True,
        store=SQLiteThreadStore(tmp_path / "thread.sqlite"),
        catalog=lambda _: [row],
        grants=["mail.read"],
        gateway=gateway,
        read=read,
    )
    client = connect(ports, mode="assist", asynchronous=True)
    try:
        result = await client.invoke(thread_id="a", request_id="one", text="核对 m1")
        assert result["message"] == "已核对"
        assert len(wire) == result["model_calls"] == 2
        attempts = result["attempts"]
        assert [a["input_tokens"] for a in attempts] == [40, 8, 8, 40]
        assert [a["output_tokens"] for a in attempts] == [5, 3, 3, 5]
        assert [a["retry"] for a in attempts] == [False, False, True, False]
        assert all(a["headers_ms"] is not None for a in attempts)
        assert all(
            x["prompt_cache_hit_tokens"] == 12
            and x["input_tokens"] == 40
            and x["output_tokens"] == 5
            for x in result["usage"]
        )
        assert wire[0]["tool_choice"] == "auto"
        assert wire[0]["tools"][0]["function"]["name"] == "read_mail"
        proposal, observation = wire[1]["messages"][-2:]
        assert proposal["role"] == "assistant" and observation["role"] == "tool"
        assert proposal["reasoning_content"] == "volatile-only"
        assert proposal["tool_calls"][0]["id"] == observation["tool_call_id"] == "r1"
        assert json.loads(proposal["tool_calls"][0]["function"]["arguments"]) == {
            "key": "m1"
        }
        assert json.loads(observation["content"])["output"]["count"] == 1
        await client.invoke(thread_id="a", request_id="two", text="谢谢")
        assert "volatile-only" not in str(wire[2])
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_invalid_tool_arguments():
    def respond(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "id": "r1",
                                    "function": {
                                        "name": "read_mail",
                                        "arguments": "[]",
                                    },
                                }
                            ]
                        },
                    }
                ]
            },
        )

    gateway = NativeGateway(_settings(), transport=httpx.MockTransport(respond))
    with pytest.raises(GatewayError, match="model_gateway_invalid_response"):
        await gateway(messages=[Message("user", "核对")], tools=[], tool_choice="none")


@pytest.mark.asyncio
async def test_native_timeout_keeps_only_safe_diagnostics():
    def timeout(request):
        raise httpx.ReadTimeout("private provider detail")

    gateway = NativeGateway(_settings(), transport=httpx.MockTransport(timeout))
    with pytest.raises(GatewayError) as error:
        await gateway(messages=[Message("user", "核对")], tools=[], tool_choice="none")
    assert str(error.value) == "model_gateway_timeout"
    assert error.value.transport_kind == "ReadTimeout"
    assert error.value.elapsed_ms is not None
