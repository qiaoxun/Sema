"""Async OpenAI-compatible chat-completions client with circuit breaker and bounded retries."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Self

import httpx

from semantic_layer.config import Settings

CircuitState = Literal["closed", "open", "half_open"]
LLMErrorReason = Literal[
    "invalid_input",
    "timeout",
    "transport_error",
    "http_error",
    "circuit_open",
    "invalid_response",
]

_RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})


class LLMError(RuntimeError):
    """Error raised when the chat LLM is unavailable or returns an unusable response."""

    def __init__(
        self,
        message: str,
        *,
        reason: LLMErrorReason = "http_error",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason: LLMErrorReason = reason
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One function call requested by the model; ``arguments`` is None when unparsable."""

    id: str
    name: str
    raw_arguments: str
    arguments: dict[str, Any] | None


@dataclass(slots=True)
class LLMTokens:
    """Token accounting reported by the provider for one completion."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def add(self, other: LLMTokens) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Parsed chat completion: final content, requested tool calls, finish reason, usage."""

    content: str | None
    tool_calls: tuple[ToolCall, ...]
    finish_reason: str
    usage: LLMTokens = field(default_factory=LLMTokens)
    model: str = ""
    duration_ms: int = 0


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class LLMClient:
    """Async OpenAI-compatible chat client using native ``tools`` function calling."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout_ms: int = 20_000,
        max_tokens: int = 2048,
        temperature: float = 0.0,
        circuit_fail_threshold: int = 5,
        circuit_reset_sec: int = 30,
        max_retries: int = 1,
        retry_backoff_sec: float = 0.2,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError("base_url must not be empty")
        if not model.strip():
            raise ValueError("model must not be empty")
        if timeout_ms < 1:
            raise ValueError("timeout_ms must be positive")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if not 0.0 <= temperature <= 2.0:
            raise ValueError("temperature must be between 0 and 2")
        if circuit_fail_threshold < 1:
            raise ValueError("circuit_fail_threshold must be >= 1")
        if circuit_reset_sec < 1:
            raise ValueError("circuit_reset_sec must be >= 1")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if retry_backoff_sec < 0:
            raise ValueError("retry_backoff_sec must be >= 0")

        self._base_url = cleaned_url
        self._model = model.strip()
        stripped_key = api_key.strip() if api_key else None
        self._api_key = stripped_key or None
        self._timeout_ms = timeout_ms
        self._max_tokens = max_tokens
        self._temperature = float(temperature)
        self._circuit_fail_threshold = circuit_fail_threshold
        self._circuit_reset_sec = circuit_reset_sec
        self._max_retries = max_retries
        self._retry_backoff_sec = retry_backoff_sec
        self._transport = transport
        self._clock: Callable[[], float] = clock or time.monotonic

        self._state: CircuitState = "closed"
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._half_open_in_flight = False

    def __repr__(self) -> str:
        return (
            f"LLMClient(base_url={self._base_url!r}, model={self._model!r}, "
            f"has_api_key={self._api_key is not None})"
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> Self | None:
        """Build an LLMClient from Settings, or None when the LLM is not configured."""
        if settings.llm_base_url is None or settings.llm_model is None:
            return None
        api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
        return cls(
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            api_key=api_key,
            timeout_ms=settings.llm_timeout_ms,
            max_tokens=settings.llm_max_tokens,
            temperature=settings.llm_temperature,
            circuit_fail_threshold=settings.llm_circuit_fail_threshold,
            circuit_reset_sec=settings.llm_circuit_reset_sec,
            transport=transport,
            clock=clock,
        )

    async def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        *,
        timeout_ms: int | None = None,
    ) -> LLMResponse:
        """Request one completion; retry transient transport/5xx failures within a bounded budget."""
        if not messages:
            raise LLMError("messages must not be empty", reason="invalid_input")

        is_probe = self._acquire_circuit_slot()
        attempts = self._max_retries + 1
        try:
            for attempt in range(attempts):
                try:
                    response = await self._request_completion(
                        messages, tools, timeout_ms=timeout_ms
                    )
                except LLMError as exc:
                    transient = exc.reason in {"timeout", "transport_error"} or (
                        exc.reason == "http_error" and exc.status_code in _RETRYABLE_STATUS_CODES
                    )
                    if not transient or attempt + 1 >= attempts:
                        self._record_failure(is_probe=is_probe)
                        raise
                    if self._retry_backoff_sec:
                        await asyncio.sleep(self._retry_backoff_sec * (attempt + 1))
                    continue
                self._record_success()
                return response
        finally:
            if is_probe:
                self._half_open_in_flight = False
        raise LLMError("Chat request exhausted retries", reason="transport_error")

    def _acquire_circuit_slot(self) -> bool:
        now = self._clock()
        if self._state == "open":
            if now < self._open_until:
                raise LLMError("LLM circuit breaker is open", reason="circuit_open")
            self._state = "half_open"
            self._half_open_in_flight = True
            return True
        if self._state == "half_open":
            if self._half_open_in_flight:
                raise LLMError("LLM circuit breaker is half-open", reason="circuit_open")
            self._half_open_in_flight = True
            return True
        return False

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._state = "closed"
        self._open_until = 0.0

    def _record_failure(self, *, is_probe: bool) -> None:
        if is_probe or self._state == "half_open":
            self._state = "open"
            self._open_until = self._clock() + self._circuit_reset_sec
            self._consecutive_failures = self._circuit_fail_threshold
            return
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._circuit_fail_threshold:
            self._state = "open"
            self._open_until = self._clock() + self._circuit_reset_sec

    async def _request_completion(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        *,
        timeout_ms: int | None,
    ) -> LLMResponse:
        effective_timeout = self._timeout_ms if timeout_ms is None else max(1, timeout_ms)
        url = f"{self._base_url}/chat/completions"
        headers: dict[str, str] = {}
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [dict(message) for message in messages],
            "max_tokens": self._max_tokens,
            "temperature": self._temperature,
        }
        if tools:
            payload["tools"] = [dict(tool) for tool in tools]
            payload["tool_choice"] = "auto"

        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=effective_timeout / 1000.0,
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LLMError("LLM request timed out", reason="timeout") from exc
        except httpx.HTTPError as exc:
            raise LLMError("LLM HTTP request failed", reason="transport_error") from exc

        duration_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code >= 400:
            raise LLMError(
                f"LLM service returned HTTP {response.status_code}",
                reason="http_error",
                status_code=response.status_code,
            )
        try:
            body: Any = response.json()
        except (ValueError, TypeError) as exc:
            raise LLMError("LLM service returned invalid JSON", reason="invalid_response") from exc

        content, tool_calls, finish_reason, usage, model = self._parse_completion(body)
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            model=model,
            duration_ms=duration_ms,
        )

    def _parse_completion(
        self, body: Any
    ) -> tuple[str | None, tuple[ToolCall, ...], str, LLMTokens, str]:
        if not isinstance(body, dict):
            raise LLMError("LLM response must be a JSON object", reason="invalid_response")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError("LLM response contains no choices", reason="invalid_response")
        first = choices[0]
        message = first.get("message")
        if not isinstance(message, dict):
            raise LLMError("LLM response message is missing", reason="invalid_response")

        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise LLMError("LLM response content must be a string", reason="invalid_response")
        raw_finish = first.get("finish_reason")
        finish_reason = raw_finish if isinstance(raw_finish, str) and raw_finish else "stop"

        raw_calls = message.get("tool_calls")
        if raw_calls is None:
            raw_calls = []
        if not isinstance(raw_calls, list):
            raise LLMError("LLM tool_calls must be a list", reason="invalid_response")

        tool_calls: list[ToolCall] = []
        for item in raw_calls:
            if not isinstance(item, dict) or item.get("type", "function") != "function":
                raise LLMError("LLM tool call must be of type function", reason="invalid_response")
            function = item.get("function")
            if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"]:
                raise LLMError("LLM tool call is missing a function name", reason="invalid_response")
            raw_id = item.get("id")
            call_id = raw_id if isinstance(raw_id, str) and raw_id else f"call_{uuid.uuid4().hex[:12]}"
            raw_arguments = function.get("arguments")
            if isinstance(raw_arguments, str):
                arguments_text = raw_arguments
                try:
                    parsed: Any = json.loads(raw_arguments) if raw_arguments.strip() else {}
                except json.JSONDecodeError:
                    parsed = None
            elif isinstance(raw_arguments, dict):
                arguments_text = json.dumps(raw_arguments)
                parsed = raw_arguments
            elif raw_arguments is None:
                arguments_text = "{}"
                parsed = {}
            else:
                raise LLMError("LLM tool call arguments must be a JSON string", reason="invalid_response")
            tool_calls.append(
                ToolCall(
                    id=call_id,
                    name=function["name"],
                    raw_arguments=arguments_text,
                    arguments=parsed if isinstance(parsed, dict) else None,
                )
            )

        raw_usage = body.get("usage")
        usage_map = raw_usage if isinstance(raw_usage, dict) else {}
        usage = LLMTokens(
            prompt_tokens=_non_negative_int(usage_map.get("prompt_tokens")),
            completion_tokens=_non_negative_int(usage_map.get("completion_tokens")),
            total_tokens=_non_negative_int(usage_map.get("total_tokens")),
        )
        model = body.get("model")
        return content, tuple(tool_calls), finish_reason, usage, model if isinstance(model, str) else self._model


__all__ = [
    "CircuitState",
    "LLMClient",
    "LLMError",
    "LLMErrorReason",
    "LLMResponse",
    "LLMTokens",
    "ToolCall",
]
