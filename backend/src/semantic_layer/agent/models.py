"""Request, event, and result contracts for the built-in agent (`POST /api/v1/agent/ask`)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.retrieval.models import AgentToolErrorPayload

AgentRunStatus = Literal["completed", "iteration_limit", "deadline_exceeded", "failed"]
ToolOutcomeStatus = Literal["success", "error"]
GovernanceStatus = Literal["verified", "unverified", "mixed", "none"]


class _StrictModel(BaseModel):
    """Base model forbidding undeclared agent request properties."""

    model_config = ConfigDict(extra="forbid")


class AskRequest(_StrictModel):
    """Natural-language question handed to the agent tool loop."""

    question: str = Field(min_length=1, max_length=2_000)
    dry_run: bool = False
    domain: str | None = Field(default=None, max_length=200)


class RunStartedEvent(BaseModel):
    """Emitted once the run passes pre-flight checks and the loop begins."""

    event: Literal["run_started"] = "run_started"
    run_id: str
    trace_id: str
    dry_run: bool
    model: str


class ToolCallEvent(BaseModel):
    """Emitted before the agent executes a tool call requested by the model."""

    event: Literal["tool_call"] = "tool_call"
    turn: int
    call_id: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResultEvent(BaseModel):
    """Emitted after a tool call with the full redacted payload for the client."""

    event: Literal["tool_result"] = "tool_result"
    turn: int
    call_id: str
    tool: str
    status: ToolOutcomeStatus
    duration_ms: int
    error_code: str | None = None
    result: dict[str, Any] | None = None
    llm_rows_shown: int | None = None


class AnswerEvent(BaseModel):
    """Emitted when the model produces its final natural-language answer."""

    event: Literal["answer"] = "answer"
    text: str
    governance_status: GovernanceStatus = "none"
    query_ids: list[str] = Field(default_factory=list)


class ToolCallSummary(BaseModel):
    """Compact per-call record used in the finished summary and audit lineage."""

    turn: int
    tool: str
    status: ToolOutcomeStatus
    error_code: str | None = None
    duration_ms: int = 0
    query_id: str | None = None


class LLMUsage(BaseModel):
    """Aggregated token and latency accounting for one run."""

    model: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    llm_calls: int = 0
    llm_ms: int = 0


class RunFinishedEvent(BaseModel):
    """Terminal event carrying the run summary and an optional self-healing error."""

    event: Literal["run_finished"] = "run_finished"
    run_id: str
    trace_id: str
    status: AgentRunStatus
    dry_run: bool
    turns: int
    tool_calls: list[ToolCallSummary] = Field(default_factory=list)
    answer: str | None = None
    governance_status: GovernanceStatus = "none"
    query_ids: list[str] = Field(default_factory=list)
    usage: LLMUsage = Field(default_factory=LLMUsage)
    duration_ms: int = 0
    error: AgentToolErrorPayload | None = None


AgentRunEvent = (
    RunStartedEvent | ToolCallEvent | ToolResultEvent | AnswerEvent | RunFinishedEvent
)


class AgentRunResult(BaseModel):
    """Non-streaming response: every event plus the terminal summary."""

    events: list[AgentRunEvent] = Field(default_factory=list)
    finished: RunFinishedEvent


__all__ = [
    "AgentRunEvent",
    "AgentRunResult",
    "AgentRunStatus",
    "AnswerEvent",
    "AskRequest",
    "GovernanceStatus",
    "LLMUsage",
    "RunFinishedEvent",
    "RunStartedEvent",
    "ToolCallEvent",
    "ToolCallSummary",
    "ToolOutcomeStatus",
    "ToolResultEvent",
]
