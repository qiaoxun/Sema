from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from semantic_layer.agent.llm_client import LLMClient, LLMError
from semantic_layer.config import Settings

BASE_URL = "http://llm.test/v1"
_MESSAGES = [{"role": "user", "content": "hello"}]
_TOOLS = [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}]


def _settings(**overrides: Any) -> Settings:
    return Settings(
        meta_db_dsn="postgresql://unused",
        master_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        **overrides,
    )


def _completion(*, content: Any = None, tool_calls: list[dict[str, Any]] | None = None, finish: str = "stop"):
    return {
        "model": "test-llm",
        "choices": [{"message": {"role": "assistant", "content": content, "tool_calls": tool_calls}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
    }


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _client(handler, **kwargs: Any) -> tuple[LLMClient, _Clock]:
    clock = _Clock()
    client = LLMClient(
        base_url=BASE_URL,
        model="test-llm",
        transport=httpx.MockTransport(handler),
        clock=clock,
        retry_backoff_sec=0.0,
        **kwargs,
    )
    return client, clock


@pytest.mark.asyncio
async def test_chat_sends_openai_compatible_tool_calling_request_and_parses_response() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json=_completion(
                tool_calls=[
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {"name": "search_semantic_assets", "arguments": '{"query": "gmv"}'},
                    }
                ],
                finish="tool_calls",
            ),
        )

    client, _ = _client(handler, api_key="secret-key", max_tokens=512, temperature=0.2)
    response = await client.chat(_MESSAGES, _TOOLS)

    request = captured[0]
    assert str(request.url) == f"{BASE_URL}/chat/completions"
    assert request.headers["Authorization"] == "Bearer secret-key"
    body = json.loads(request.content)
    assert body["model"] == "test-llm"
    assert body["messages"] == _MESSAGES
    assert body["tools"] == _TOOLS
    assert body["tool_choice"] == "auto"
    assert body["max_tokens"] == 512
    assert body["temperature"] == pytest.approx(0.2)

    assert response.content is None
    assert response.finish_reason == "tool_calls"
    assert response.model == "test-llm"
    assert response.usage.prompt_tokens == 12
    assert response.usage.completion_tokens == 7
    assert response.usage.total_tokens == 19
    call = response.tool_calls[0]
    assert call.id == "call_abc"
    assert call.name == "search_semantic_assets"
    assert call.arguments == {"query": "gmv"}
    assert call.raw_arguments == '{"query": "gmv"}'


@pytest.mark.asyncio
async def test_chat_parses_plain_answer_without_tools_and_omits_tools_field() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_completion(content="All good."))

    client, _ = _client(handler)
    response = await client.chat(_MESSAGES, [])
    assert response.content == "All good."
    assert response.tool_calls == ()
    assert "tools" not in json.loads(captured[0].content)
    assert "Authorization" not in captured[0].headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, expected",
    [
        ("", {}),
        ('{"a": 1}', {"a": 1}),
        ({"a": 1}, {"a": 1}),
        (None, {}),
        ("not json", None),
    ],
)
async def test_chat_argument_parsing_is_lenient_but_flags_unparsable_json(arguments: Any, expected: Any) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_completion(
                tool_calls=[{"id": "c1", "type": "function", "function": {"name": "t", "arguments": arguments}}]
            ),
        )

    client, _ = _client(handler)
    response = await client.chat(_MESSAGES, _TOOLS)
    assert response.tool_calls[0].arguments == expected


def test_from_settings_returns_none_when_unconfigured() -> None:
    assert LLMClient.from_settings(_settings()) is None
    configured = LLMClient.from_settings(
        _settings(llm_base_url="http://llm.test/v1/", llm_model="m", llm_api_key="k", llm_timeout_ms=1234)
    )
    assert configured is not None
    assert configured.model == "m"
    assert configured.timeout_ms == 1234
    assert "has_api_key=True" in repr(configured)


def test_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="base_url"):
        LLMClient(base_url="  ", model="m")
    with pytest.raises(ValueError, match="model"):
        LLMClient(base_url=BASE_URL, model=" ")
    with pytest.raises(ValueError, match="temperature"):
        LLMClient(base_url=BASE_URL, model="m", temperature=3.0)
    with pytest.raises(ValueError, match="llm_base_url"):
        _settings(llm_base_url="http://llm.test/v1")
    with pytest.raises(ValueError, match="http://"):
        _settings(llm_base_url="ftp://llm.test/v1", llm_model="m")
    assert _settings(llm_base_url="   ", llm_model="", llm_api_key="").llm_base_url is None


@pytest.mark.asyncio
async def test_http_4xx_is_not_retried() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": "bad"})

    client, _ = _client(handler)
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "http_error"
    assert excinfo.value.status_code == 400
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [502, 503, 504])
async def test_transient_5xx_is_retried_once_then_succeeds(status_code: int) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status_code, json={"error": "upstream"})
        return httpx.Response(200, json=_completion(content="ok"))

    client, _ = _client(handler)
    response = await client.chat(_MESSAGES, _TOOLS)
    assert response.content == "ok"
    assert calls == 2


@pytest.mark.asyncio
async def test_transport_error_exhausts_retries_and_reports_reason() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=_request)

    client, _ = _client(handler, max_retries=1)
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "transport_error"


@pytest.mark.asyncio
async def test_timeout_maps_to_timeout_reason() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client, _ = _client(handler, max_retries=0)
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "timeout"


@pytest.mark.asyncio
async def test_invalid_payloads_are_rejected_as_invalid_response() -> None:
    bad_bodies: list[Any] = [
        [],
        {},
        {"choices": []},
        {"choices": [{"message": "nope"}]},
        {"choices": [{"message": {"content": 5}}]},
        {"choices": [{"message": {"tool_calls": "x"}}]},
        {"choices": [{"message": {"tool_calls": [{"type": "builtin", "function": {"name": "n", "arguments": "{}"}}]}}]},
        {"choices": [{"message": {"tool_calls": [{"type": "function", "function": {"name": "", "arguments": "{}"}}]}}]},
        {"choices": [{"message": {"tool_calls": [{"type": "function", "function": {"name": "n", "arguments": 5}}]}}]},
    ]
    for body in bad_bodies:
        client, _ = _client(lambda _r, body=body: httpx.Response(200, json=body))
        with pytest.raises(LLMError) as excinfo:
            await client.chat(_MESSAGES, _TOOLS)
        assert excinfo.value.reason == "invalid_response", body


@pytest.mark.asyncio
async def test_non_json_body_is_invalid_response() -> None:
    client, _ = _client(lambda _r: httpx.Response(200, text="not json"))
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "invalid_response"


@pytest.mark.asyncio
async def test_circuit_breaker_opens_and_half_open_probe_recovers() -> None:
    calls = 0
    failing = {"value": True}

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failing["value"]:
            return httpx.Response(500, json={"error": "down"})
        return httpx.Response(200, json=_completion(content="back"))

    client, clock = _client(handler, circuit_fail_threshold=2, circuit_reset_sec=30, max_retries=0)
    for _ in range(2):
        with pytest.raises(LLMError):
            await client.chat(_MESSAGES, _TOOLS)
    assert calls == 2

    # Open: rejected without touching the network.
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "circuit_open"
    assert calls == 2

    # Reset elapsed -> single half-open probe; it fails -> open again.
    clock.now += 31
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "http_error"
    assert calls == 3
    with pytest.raises(LLMError) as excinfo:
        await client.chat(_MESSAGES, _TOOLS)
    assert excinfo.value.reason == "circuit_open"
    assert calls == 3

    # Probe succeeds -> closed, and normal traffic flows again.
    failing["value"] = False
    clock.now += 31
    assert (await client.chat(_MESSAGES, _TOOLS)).content == "back"
    assert (await client.chat(_MESSAGES, _TOOLS)).content == "back"
    assert calls == 5


@pytest.mark.asyncio
async def test_chat_rejects_empty_messages() -> None:
    client, _ = _client(lambda _r: httpx.Response(200, json=_completion()))
    with pytest.raises(LLMError) as excinfo:
        await client.chat([], _TOOLS)
    assert excinfo.value.reason == "invalid_input"
