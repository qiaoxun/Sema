"""Bounded LLM tool loop that answers a natural-language question through AgentToolService.

Every tool call executes in-process as the verified caller, so RLS, CLS, partition, read-only,
timeout, and audit guardrails apply unchanged. The LLM holds no credentials and cannot escalate.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol
from uuid import UUID

from pydantic import ValidationError

from semantic_layer.agent.llm_client import LLMClient, LLMError
from semantic_layer.agent.models import (
    AgentRunEvent,
    AgentRunStatus,
    AgentTurnPublic,
    AgentTurnToolCall,
    AnswerEvent,
    AskRequest,
    GovernanceStatus,
    LLMUsage,
    NewConversationTurn,
    RunFinishedEvent,
    RunStartedEvent,
    ToolCallEvent,
    ToolCallSummary,
    ToolResultEvent,
)
from semantic_layer.agent.prompts import build_system_prompt
from semantic_layer.agent.tools import TOOL_SCHEMAS, ToolOutcome, execute_tool
from semantic_layer.auth.context import CallerContext
from semantic_layer.config import DEFAULT_AGENT_CONVERSATION_CONTEXT_TURNS, Settings
from semantic_layer.observability import (
    AGENT_CONVERSATION_TURNS_TOTAL,
    AGENT_LLM_TOKENS_TOTAL,
    AGENT_RUN_DURATION_SECONDS,
    AGENT_RUNS_TOTAL,
    trace_span,
)
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter, RateLimitExceeded
from semantic_layer.service.agent_service import (
    AgentServiceError,
    AgentToolService,
    AuditEvent,
    AuditSink,
    NoopAuditSink,
    _audit_status_for_error,
    _sanitize_mapping,
)

_logger = logging.getLogger(__name__)

AGENT_TOOL_NAME = "agent_run"
_GOVERNED_EXECUTION_TOOLS = frozenset({"execute_semantic_query"})
_EXPLORATORY_EXECUTION_TOOLS = frozenset({"execute_exploratory_query"})
# Arguments of a replayed tool call are omitted (not truncated) past this size to keep context bounded.
_CONTEXT_ARGUMENT_CHARS = 2_000


class ConversationStore(Protocol):
    """Persistence the runner needs for stored conversations (satisfied by AgentConversationStore)."""

    async def load_context(
        self,
        *,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
        max_turns: int,
    ) -> list[AgentTurnPublic] | None: ...

    async def append_turn(
        self,
        *,
        conversation_id: UUID,
        tenant_id: str,
        user_id: str,
        turn: NewConversationTurn,
    ) -> int | None: ...


def _new_run_id() -> str:
    return f"run_{uuid.uuid4().hex}"


def _error_from_llm(exc: LLMError, *, trace_id: str) -> AgentServiceError:
    if exc.reason == "circuit_open":
        code, status, message = "AGENT_LLM_UNAVAILABLE", 503, "LLM service is temporarily unavailable."
    elif exc.reason == "timeout":
        code, status, message = "AGENT_LLM_TIMEOUT", 504, "LLM request timed out."
    else:
        code, status, message = "AGENT_LLM_ERROR", 502, "LLM request failed."
    return AgentServiceError.sanitized(
        error_code=code,
        http_status=status,
        retryable_by_agent=True,
        message=message,
        details={"reason": exc.reason, "status_code": exc.status_code},
        suggested_fix="Retry the question or contact an administrator with the trace_id.",
        trace_id=trace_id,
    )


def _governance(governed_executed: bool, exploratory_executed: bool) -> GovernanceStatus:
    if governed_executed and exploratory_executed:
        return "mixed"
    if exploratory_executed:
        return "unverified"
    if governed_executed:
        return "verified"
    return "none"


def _safe_validation_errors(exc: ValidationError) -> list[dict[str, str]]:
    return [
        {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": str(err.get("msg", "")),
            "type": str(err.get("type", "")),
        }
        for err in exc.errors(include_url=False, include_input=False)
    ]


def _refused_call_payload(
    *,
    error_code: str,
    message: str,
    details: dict[str, Any],
    suggested_fix: str,
    trace_id: str,
) -> dict[str, Any]:
    return AgentServiceError.sanitized(
        error_code=error_code,
        http_status=422,
        retryable_by_agent=True,
        message=message,
        details=details,
        suggested_fix=suggested_fix,
        trace_id=trace_id,
    ).to_dict()


def _refused_outcome(*, name: str, payload: dict[str, Any], error_code: str) -> ToolOutcome:
    return ToolOutcome(
        name=name,
        arguments={},
        status="error",
        error_code=error_code,
        client_result=payload,
        llm_result=payload,
    )


def _render_prior_turn(turn: AgentTurnPublic) -> str:
    """Render one stored turn as the assistant's earlier message: its answer plus a tool-call digest.

    Stored results are never replayed; the digest carries only what the model needs to reuse or
    adjust an earlier query (tool, arguments, outcome, query_id).
    """
    if turn.answer:
        text = turn.answer
    else:
        text = (
            "(No answer was produced in this turn"
            f"{f': {turn.error.error_code}' if turn.error is not None else ''}.)"
        )
    entries: list[str] = []
    for call in turn.tool_calls:
        arguments_json = json.dumps(call.arguments, default=str, separators=(",", ":"))
        entry: dict[str, Any] = {"tool": call.tool, "status": call.status}
        if call.query_id:
            entry["query_id"] = call.query_id
        if call.error_code:
            entry["error_code"] = call.error_code
        entry["arguments"] = (
            call.arguments if len(arguments_json) <= _CONTEXT_ARGUMENT_CHARS
            else f"<omitted: {len(arguments_json)} chars>"
        )
        entries.append(f"- {json.dumps(entry, default=str, separators=(',', ':'))}")
    if not entries:
        return text
    return f"{text}\n\n[Tool calls made in this turn]\n" + "\n".join(entries)


def _context_messages(turns: list[AgentTurnPublic]) -> list[dict[str, Any]]:
    """Chronological user/assistant pairs replayed ahead of the current question."""
    messages: list[dict[str, Any]] = []
    for turn in turns:
        messages.append({"role": "user", "content": turn.question})
        messages.append({"role": "assistant", "content": _render_prior_turn(turn)})
    return messages


@dataclass(slots=True)
class PreparedRun:
    """A run that passed validation, configuration, and rate-limit checks."""

    request: AskRequest
    caller: CallerContext
    run_id: str
    system_prompt: str
    conversation_id: UUID | None = None
    context_turns: list[AgentTurnPublic] = field(default_factory=list)


class AgentRunner:
    """Runs one bounded agent loop per request: LLM turn -> one tool call -> repeat -> answer."""

    def __init__(
        self,
        *,
        service: AgentToolService,
        llm_client: LLMClient | None,
        audit_sink: AuditSink | None = None,
        max_turns: int = 10,
        max_retries_per_tool: int = 2,
        deadline_sec: float = 60.0,
        tool_result_row_cap: int = 50,
        rate_limit_max_runs: int = 10,
        rate_limit_window_sec: int = 60,
        conversation_store: ConversationStore | None = None,
        conversation_context_turns: int = DEFAULT_AGENT_CONVERSATION_CONTEXT_TURNS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_turns < 1:
            raise ValueError("max_turns must be >= 1")
        if max_retries_per_tool < 0:
            raise ValueError("max_retries_per_tool must be >= 0")
        if deadline_sec <= 0:
            raise ValueError("deadline_sec must be > 0")
        if tool_result_row_cap < 1:
            raise ValueError("tool_result_row_cap must be >= 1")
        if rate_limit_max_runs < 1:
            raise ValueError("rate_limit_max_runs must be >= 1")
        if rate_limit_window_sec < 1:
            raise ValueError("rate_limit_window_sec must be >= 1")
        if conversation_context_turns < 1:
            raise ValueError("conversation_context_turns must be >= 1")

        self._service = service
        self._llm = llm_client
        self._audit_sink: AuditSink = audit_sink or NoopAuditSink()
        self._max_turns = max_turns
        self._max_retries_per_tool = max_retries_per_tool
        self._deadline_sec = deadline_sec
        self._row_cap = tool_result_row_cap
        self._rate_capacity = rate_limit_max_runs
        self._rate_window = rate_limit_window_sec
        self._conversation_store = conversation_store
        self._context_turns = conversation_context_turns
        self._clock: Callable[[], float] = clock or time.monotonic
        self._rate_limiter = InMemoryRateLimiter(
            capacity=rate_limit_max_runs,
            refill_per_sec=rate_limit_max_runs / rate_limit_window_sec,
            clock=self._clock,
        )

    @classmethod
    def from_settings(
        cls,
        *,
        service: AgentToolService,
        settings: Settings,
        audit_sink: AuditSink | None = None,
        conversation_store: ConversationStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> AgentRunner:
        """Build an AgentRunner from application Settings; dark until llm_* is configured."""
        return cls(
            service=service,
            llm_client=LLMClient.from_settings(settings, clock=clock),
            audit_sink=audit_sink,
            max_turns=settings.agent_max_turns,
            max_retries_per_tool=settings.agent_max_retries_per_tool,
            deadline_sec=settings.agent_deadline_sec,
            tool_result_row_cap=settings.agent_tool_result_row_cap,
            rate_limit_max_runs=settings.agent_rate_limit_max_runs,
            rate_limit_window_sec=settings.agent_rate_limit_window_sec,
            conversation_store=conversation_store,
            conversation_context_turns=settings.agent_conversation_context_turns,
            clock=clock,
        )

    @property
    def is_configured(self) -> bool:
        return self._llm is not None

    def update_runtime_config(
        self,
        *,
        llm_client: LLMClient | None,
        max_turns: int,
        max_retries_per_tool: int,
        deadline_sec: float,
        tool_result_row_cap: int,
        rate_limit_max_runs: int,
        rate_limit_window_sec: int,
        conversation_context_turns: int | None = None,
    ) -> None:
        """Hot-apply settings; the limiter is rebuilt (buckets reset) only when its limits change."""
        self._llm = llm_client
        self._max_turns = max_turns
        self._max_retries_per_tool = max_retries_per_tool
        self._deadline_sec = deadline_sec
        self._row_cap = tool_result_row_cap
        if conversation_context_turns is not None and conversation_context_turns >= 1:
            self._context_turns = conversation_context_turns
        if (rate_limit_max_runs, rate_limit_window_sec) != (self._rate_capacity, self._rate_window):
            self._rate_capacity = rate_limit_max_runs
            self._rate_window = rate_limit_window_sec
            self._rate_limiter = InMemoryRateLimiter(
                capacity=rate_limit_max_runs,
                refill_per_sec=rate_limit_max_runs / rate_limit_window_sec,
                clock=self._clock,
            )

    async def prepare(self, raw_payload: Any, caller: CallerContext) -> PreparedRun:
        """Validate, check configuration and rate limit; raise an audited AgentServiceError otherwise."""
        run_id = _new_run_id()
        is_mapping = isinstance(raw_payload, Mapping)
        sanitized_payload = _sanitize_mapping(dict(raw_payload) if is_mapping else {})
        try:
            request = AskRequest.model_validate(dict(raw_payload) if is_mapping else {})
        except ValidationError as exc:
            await self._reject(
                run_id=run_id,
                caller=caller,
                payload=sanitized_payload,
                error_code="INVALID_REQUEST",
                http_status=422,
                message="Agent ask request validation failed.",
                details={"validation_errors": _safe_validation_errors(exc)},
                suggested_fix="Send a JSON object with a non-empty 'question' string.",
            )
        question = request.question.strip()
        if not question:
            await self._reject(
                run_id=run_id,
                caller=caller,
                payload=sanitized_payload,
                error_code="INVALID_REQUEST",
                http_status=422,
                message="'question' must not be blank.",
                details={},
                suggested_fix="Provide the business question to answer.",
            )
        if self._llm is None:
            await self._reject(
                run_id=run_id,
                caller=caller,
                payload=sanitized_payload,
                error_code="AGENT_NOT_CONFIGURED",
                http_status=503,
                message="The built-in agent is not configured.",
                details={},
                suggested_fix="Set llm_base_url and llm_model in System Settings.",
                retryable=False,
            )
        conversation_id = request.conversation_id
        context_turns: list[AgentTurnPublic] = []
        if conversation_id is not None:
            context_turns = await self._load_conversation_context(
                conversation_id, caller, run_id, payload=sanitized_payload
            )
        try:
            await self._rate_limiter.consume(f"{caller.tenant_id}:{caller.user_id}")
        except RateLimitExceeded as exc:
            await self._reject(
                run_id=run_id,
                caller=caller,
                payload=sanitized_payload,
                error_code="RATE_LIMITED",
                http_status=429,
                message="Agent run rate limit exceeded.",
                details={"retry_after_sec": round(exc.retry_after_sec, 3)},
                suggested_fix=f"Wait {exc.retry_after_sec:.1f}s before asking again.",
            )

        normalized = request.model_copy(
            update={
                "question": question,
                "domain": (request.domain.strip() or None) if request.domain else None,
            }
        )
        return PreparedRun(
            request=normalized,
            caller=caller,
            run_id=run_id,
            system_prompt=build_system_prompt(
                domain=normalized.domain,
                dry_run=normalized.dry_run,
                in_conversation=conversation_id is not None,
            ),
            conversation_id=conversation_id,
            context_turns=context_turns,
        )

    async def _load_conversation_context(
        self,
        conversation_id: UUID,
        caller: CallerContext,
        run_id: str,
        *,
        payload: dict[str, Any],
    ) -> list[AgentTurnPublic]:
        """Load the recent turns of the caller's conversation; reject the run if it is not theirs."""
        store = self._conversation_store

        async def reject_not_found() -> NoReturn:
            await self._reject(
                run_id=run_id,
                caller=caller,
                payload=payload,
                error_code="CONVERSATION_NOT_FOUND",
                http_status=404,
                message="Conversation not found.",
                details={"conversation_id": str(conversation_id)},
                suggested_fix=(
                    "Create a conversation with POST /api/v1/agent/conversations and pass its id, "
                    "or omit conversation_id."
                ),
                retryable=False,
            )

        if store is None:
            await reject_not_found()
        try:
            loaded = await store.load_context(
                conversation_id=conversation_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                max_turns=self._context_turns,
            )
        except Exception as exc:  # noqa: BLE001 — storage faults reject the run before any LLM call
            _logger.warning(
                "agent_conversation_context_load_failed",
                extra={"trace_id": caller.trace_id, "error_type": type(exc).__name__},
            )
            await self._reject(
                run_id=run_id,
                caller=caller,
                payload=payload,
                error_code="AGENT_CONVERSATION_UNAVAILABLE",
                http_status=503,
                message="Conversation storage is temporarily unavailable.",
                details={"error_type": type(exc).__name__},
                suggested_fix="Retry the question, or omit conversation_id for a one-off run.",
            )
        if loaded is None:
            await reject_not_found()
        return loaded

    async def _reject(
        self,
        *,
        run_id: str,
        caller: CallerContext,
        payload: dict[str, Any],
        error_code: str,
        http_status: int,
        message: str,
        details: dict[str, Any],
        suggested_fix: str,
        retryable: bool = True,
    ) -> NoReturn:
        err = AgentServiceError.sanitized(
            error_code=error_code,
            http_status=http_status,
            retryable_by_agent=retryable,
            message=message,
            details=details,
            suggested_fix=suggested_fix,
            trace_id=caller.trace_id,
        )
        AGENT_RUNS_TOTAL.labels(outcome="rejected").inc()
        await self._emit_audit(
            AuditEvent(
                query_id=run_id,
                trace_id=caller.trace_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                tool_name=AGENT_TOOL_NAME,
                request_payload=payload,
                status=_audit_status_for_error(err.error),
                error_code=err.error_code,
            )
        )
        raise err

    async def run(self, prepared: PreparedRun) -> AsyncIterator[AgentRunEvent]:
        """Yield run events until the model answers or a cap (turns, retries, deadline) is hit."""
        llm = self._llm
        if llm is None:  # pragma: no cover — prepare() rejects unconfigured runs first
            raise AgentServiceError.sanitized(
                error_code="AGENT_NOT_CONFIGURED",
                http_status=503,
                retryable_by_agent=False,
                message="The built-in agent is not configured.",
                trace_id=prepared.caller.trace_id,
            )

        caller = prepared.caller
        request = prepared.request
        run_id = prepared.run_id
        trace_id = caller.trace_id
        started = time.perf_counter()
        deadline = self._clock() + self._deadline_sec

        usage = LLMUsage(model=llm.model)
        tool_summaries: list[ToolCallSummary] = []
        tool_records: list[AgentTurnToolCall] = []
        query_ids: list[str] = []
        last_error_code: str | None = None
        consecutive_failures: dict[str, int] = {}
        governed_executed = False
        exploratory_executed = False
        row_count: int | None = None
        is_truncated: bool | None = None
        status: AgentRunStatus = "completed"
        finish_reason = "stop"
        error: AgentServiceError | None = None
        answer: str | None = None
        turn = 0
        conversation_seq: int | None = None
        turn_persisted = False

        def finish(run_status: AgentRunStatus, reason: str, err: AgentServiceError | None) -> None:
            nonlocal status, finish_reason, error
            status = run_status
            finish_reason = reason
            error = err

        def cancelled_error() -> AgentServiceError:
            return AgentServiceError.sanitized(
                error_code="AGENT_RUN_CANCELLED",
                http_status=499,
                retryable_by_agent=True,
                message="Agent run was cancelled before completion.",
                trace_id=trace_id,
            )

        async def persist_turn() -> None:
            """Best-effort, at-most-once save of this run as the conversation's next turn."""
            nonlocal conversation_seq, turn_persisted
            if turn_persisted:
                return
            turn_persisted = True
            store = self._conversation_store
            conversation_id = prepared.conversation_id
            if store is None or conversation_id is None:
                return
            outcome = "failed"
            try:
                conversation_seq = await store.append_turn(
                    conversation_id=conversation_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    turn=NewConversationTurn(
                        question=request.question,
                        dry_run=request.dry_run,
                        domain=request.domain,
                        run_id=run_id,
                        trace_id=trace_id,
                        status=status,
                        answer=answer,
                        governance_status=_governance(governed_executed, exploratory_executed),
                        query_ids=list(query_ids),
                        tool_calls=list(tool_records),
                        usage=usage,
                        error=error.error if error is not None else None,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                    ),
                )
                outcome = "saved" if conversation_seq is not None else "missing"
            except Exception as exc:  # noqa: BLE001 — persistence must never fail the run itself
                _logger.warning(
                    "agent_conversation_turn_persist_failed",
                    extra={"run_id": run_id, "error_type": type(exc).__name__},
                )
            AGENT_CONVERSATION_TURNS_TOTAL.labels(outcome=outcome).inc()

        yield RunStartedEvent(run_id=run_id, trace_id=trace_id, dry_run=request.dry_run, model=llm.model)

        # Earlier conversation turns precede the current question as user/assistant pairs.
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prepared.system_prompt},
            *_context_messages(prepared.context_turns),
            {"role": "user", "content": request.question},
        ]

        try:
            try:
                with trace_span(
                    "agent_run",
                    trace_id=trace_id,
                    attributes={
                        "sl.run_id": run_id,
                        "sl.dry_run": str(request.dry_run),
                        "sl.conversation_id": (
                            str(prepared.conversation_id) if prepared.conversation_id else ""
                        ),
                    },
                ):
                    while True:
                        if turn >= self._max_turns:
                            finish(
                                "iteration_limit",
                                "max_turns",
                                AgentServiceError.sanitized(
                                    error_code="AGENT_ITERATION_LIMIT",
                                    http_status=422,
                                    retryable_by_agent=True,
                                    message=f"Agent run exceeded the maximum of {self._max_turns} LLM turns.",
                                    details={
                                        "max_turns": self._max_turns,
                                        "turns": turn,
                                        "tool_calls": [item.model_dump(mode="json") for item in tool_summaries],
                                    },
                                    suggested_fix="Narrow the question or raise agent_max_turns.",
                                    trace_id=trace_id,
                                ),
                            )
                            break
                        remaining_ms = int((deadline - self._clock()) * 1000)
                        if remaining_ms <= 0:
                            finish(
                                "deadline_exceeded",
                                "deadline",
                                AgentServiceError.sanitized(
                                    error_code="AGENT_DEADLINE_EXCEEDED",
                                    http_status=504,
                                    retryable_by_agent=True,
                                    message=f"Agent run exceeded the {self._deadline_sec:g}s deadline.",
                                    details={"deadline_sec": self._deadline_sec, "turns": turn},
                                    suggested_fix="Narrow the question or raise agent_deadline_sec.",
                                    trace_id=trace_id,
                                ),
                            )
                            break

                        turn += 1
                        try:
                            with trace_span("agent_llm_turn", trace_id=trace_id, attributes={"sl.turn": turn}):
                                response = await llm.chat(messages, TOOL_SCHEMAS, timeout_ms=remaining_ms)
                        except LLMError as exc:
                            finish("failed", "llm_error", _error_from_llm(exc, trace_id=trace_id))
                            break

                        usage.llm_calls += 1
                        usage.llm_ms += response.duration_ms
                        usage.prompt_tokens += response.usage.prompt_tokens
                        usage.completion_tokens += response.usage.completion_tokens
                        usage.total_tokens += response.usage.total_tokens
                        AGENT_LLM_TOKENS_TOTAL.labels(type="prompt").inc(response.usage.prompt_tokens)
                        AGENT_LLM_TOKENS_TOTAL.labels(type="completion").inc(response.usage.completion_tokens)

                        if not response.tool_calls:
                            answer = (response.content or "").strip()
                            finish("completed", response.finish_reason, None)
                            yield AnswerEvent(
                                text=answer,
                                governance_status=_governance(governed_executed, exploratory_executed),
                                query_ids=list(query_ids),
                            )
                            break

                        # Echo the assistant message verbatim so every requested tool_call receives a reply.
                        messages.append(
                            {
                                "role": "assistant",
                                "content": response.content,
                                "tool_calls": [
                                    {
                                        "id": call.id,
                                        "type": "function",
                                        "function": {"name": call.name, "arguments": call.raw_arguments},
                                    }
                                    for call in response.tool_calls
                                ],
                            }
                        )

                        hit_retry_limit = False
                        for index, call in enumerate(response.tool_calls):
                            if index > 0:
                                # One tool call per turn: extra calls are refused, never executed.
                                outcome = _refused_outcome(
                                    name=call.name,
                                    error_code="ONE_TOOL_CALL_PER_TURN",
                                    payload=_refused_call_payload(
                                        error_code="ONE_TOOL_CALL_PER_TURN",
                                        message=(
                                            f"Tool call '{call.name}' was not executed: "
                                            "only one tool call per turn is allowed."
                                        ),
                                        details={"tool": call.name},
                                        suggested_fix="Wait for the previous tool result, then call the next tool.",
                                        trace_id=trace_id,
                                    ),
                                )
                            elif call.arguments is None:
                                outcome = _refused_outcome(
                                    name=call.name,
                                    error_code="INVALID_TOOL_ARGUMENTS",
                                    payload=_refused_call_payload(
                                        error_code="INVALID_TOOL_ARGUMENTS",
                                        message=f"Arguments for '{call.name}' are not a valid JSON object.",
                                        details={"tool": call.name},
                                        suggested_fix="Send arguments as a JSON object matching the tool schema.",
                                        trace_id=trace_id,
                                    ),
                                )
                            else:
                                failures = consecutive_failures.get(call.name, 0)
                                if failures > self._max_retries_per_tool:
                                    finish(
                                        "failed",
                                        "tool_retry_limit",
                                        AgentServiceError.sanitized(
                                            error_code="AGENT_TOOL_RETRY_LIMIT",
                                            http_status=422,
                                            retryable_by_agent=True,
                                            message=f"Tool '{call.name}' failed {failures} times in a row.",
                                            details={
                                                "tool": call.name,
                                                "failures": failures,
                                                "last_error_code": last_error_code,
                                            },
                                            suggested_fix="Explain the problem to the user or try a different approach.",
                                            trace_id=trace_id,
                                        ),
                                    )
                                    hit_retry_limit = True
                                    break

                                yield ToolCallEvent(
                                    turn=turn,
                                    call_id=call.id,
                                    tool=call.name,
                                    arguments=_sanitize_mapping(call.arguments),
                                )
                                with trace_span(
                                    "agent_tool_call",
                                    trace_id=trace_id,
                                    attributes={"sl.turn": turn, "sl.tool": call.name},
                                ):
                                    outcome = await execute_tool(
                                        call.name,
                                        call.arguments,
                                        service=self._service,
                                        caller=caller,
                                        dry_run_override=request.dry_run,
                                        row_cap=self._row_cap,
                                    )
                                if outcome.status == "success":
                                    consecutive_failures[call.name] = 0
                                else:
                                    consecutive_failures[call.name] = failures + 1
                                    last_error_code = outcome.error_code

                            tool_summaries.append(
                                ToolCallSummary(
                                    turn=turn,
                                    tool=outcome.name,
                                    status=outcome.status,
                                    error_code=outcome.error_code,
                                    duration_ms=outcome.duration_ms,
                                    query_id=outcome.query_id,
                                )
                            )
                            # Stored form keeps the arguments and the result the caller saw.
                            tool_records.append(
                                AgentTurnToolCall(
                                    turn=turn,
                                    tool=outcome.name,
                                    status=outcome.status,
                                    error_code=outcome.error_code,
                                    duration_ms=outcome.duration_ms,
                                    query_id=outcome.query_id,
                                    arguments=_sanitize_mapping(outcome.arguments),
                                    result=outcome.client_result,
                                )
                            )
                            if outcome.query_id and outcome.query_id not in query_ids:
                                query_ids.append(outcome.query_id)
                            if outcome.status == "success":
                                if outcome.name in _GOVERNED_EXECUTION_TOOLS:
                                    governed_executed = True
                                elif outcome.name in _EXPLORATORY_EXECUTION_TOOLS:
                                    exploratory_executed = True
                                result_row_count = outcome.client_result.get("row_count")
                                if isinstance(result_row_count, int):
                                    row_count = (
                                        result_row_count
                                        if row_count is None
                                        else max(row_count, result_row_count)
                                    )
                                if outcome.client_result.get("is_truncated"):
                                    is_truncated = True

                            yield ToolResultEvent(
                                turn=turn,
                                call_id=call.id,
                                tool=outcome.name,
                                status=outcome.status,
                                duration_ms=outcome.duration_ms,
                                error_code=outcome.error_code,
                                result=outcome.client_result,
                                llm_rows_shown=outcome.llm_rows_shown,
                            )
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call.id,
                                    "content": json.dumps(outcome.llm_result, default=str, separators=(",", ":")),
                                }
                            )
                        if hit_retry_limit:
                            break
            except asyncio.CancelledError:
                finish("failed", "cancelled", cancelled_error())
                raise
            except GeneratorExit:
                # Consumer disconnected: no terminal event can be delivered, but the run is still audited.
                finish("failed", "cancelled", cancelled_error())
                raise
            except Exception as exc:  # noqa: BLE001 — never leak internals; still finish the run trace
                _logger.warning(
                    "agent_run_unexpected_error",
                    extra={"run_id": run_id, "error_type": type(exc).__name__},
                )
                finish(
                    "failed",
                    "internal_error",
                    AgentServiceError.sanitized(
                        error_code="AGENT_RUN_FAILED",
                        http_status=500,
                        retryable_by_agent=True,
                        message="Agent run failed unexpectedly.",
                        details={"error_type": type(exc).__name__},
                        suggested_fix="Retry the question or contact an administrator with the trace_id.",
                        trace_id=trace_id,
                    ),
                )

            # Saved before the terminal event so a client refetching the thread finds the turn.
            await persist_turn()

            yield RunFinishedEvent(
                run_id=run_id,
                trace_id=trace_id,
                status=status,
                dry_run=request.dry_run,
                turns=turn,
                tool_calls=tool_summaries,
                answer=answer,
                governance_status=_governance(governed_executed, exploratory_executed),
                query_ids=query_ids,
                usage=usage,
                duration_ms=int((time.perf_counter() - started) * 1000),
                error=error.error if error is not None else None,
                conversation_id=(
                    str(prepared.conversation_id) if prepared.conversation_id else None
                ),
                conversation_seq=conversation_seq,
            )
        finally:
            # Metrics and audit only — never yield here (GeneratorExit forbids it).
            # A cancelled run still lands in its conversation when the save can complete.
            await persist_turn()
            duration_ms = int((time.perf_counter() - started) * 1000)
            governance = _governance(governed_executed, exploratory_executed)
            AGENT_RUNS_TOTAL.labels(outcome=status).inc()
            AGENT_RUN_DURATION_SECONDS.observe(duration_ms / 1000.0)
            await self._emit_audit(
                AuditEvent(
                    query_id=run_id,
                    trace_id=trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name=AGENT_TOOL_NAME,
                    domain_name=request.domain,
                    request_payload=_sanitize_mapping(request.model_dump(mode="json")),
                    request_fingerprint=hashlib.sha256(
                        request.question.strip().lower().encode("utf-8")
                    ).hexdigest(),
                    lineage_metadata={
                        "run_id": run_id,
                        "status": status,
                        "finish_reason": finish_reason,
                        "turns": turn,
                        "dry_run": request.dry_run,
                        "governance_status": governance,
                        "llm": usage.model_dump(mode="json"),
                        "tool_calls": [item.model_dump(mode="json") for item in tool_summaries],
                        "query_ids": query_ids,
                        "answer_chars": len(answer) if answer else 0,
                        "conversation_id": (
                            str(prepared.conversation_id) if prepared.conversation_id else None
                        ),
                        "conversation_seq": conversation_seq,
                    },
                    status=self._audit_status(status, error),
                    error_code=error.error_code if error is not None else None,
                    exec_ms=duration_ms,
                    row_count=row_count,
                    is_truncated=is_truncated,
                )
            )

    @staticmethod
    def _audit_status(status: AgentRunStatus, error: AgentServiceError | None) -> str:
        if status == "completed":
            return "success"
        if status == "iteration_limit":
            return "blocked"
        if status == "deadline_exceeded":
            return "timeout"
        if error is not None:
            return _audit_status_for_error(error.error)
        return "db_error"

    async def _emit_audit(self, event: AuditEvent) -> None:
        try:
            await self._audit_sink.record(event)
        except Exception as exc:  # noqa: BLE001 — best-effort audit must not fail the run
            _logger.warning(
                "agent_audit_sink_record_failed",
                extra={"trace_id": event.trace_id, "error_type": type(exc).__name__},
            )


__all__ = ["AGENT_TOOL_NAME", "AgentRunner", "ConversationStore", "PreparedRun"]
