"""Request, event, and result contracts for the built-in agent (`POST /api/v1/agent/ask`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.retrieval.models import AgentToolErrorPayload

AgentRunStatus = Literal["completed", "iteration_limit", "deadline_exceeded", "failed"]
ToolOutcomeStatus = Literal["success", "error"]
GovernanceStatus = Literal["verified", "unverified", "mixed", "none"]


class _StrictModel(BaseModel):
    """Base model forbidding undeclared agent request properties."""

    model_config = ConfigDict(extra="forbid")


class AskRequest(_StrictModel):
    """Natural-language question handed to the agent tool loop.

    ``conversation_id`` opts the run into a stored conversation: the server loads that
    conversation's recent turns as context and appends this run as its next turn.
    """

    question: str = Field(min_length=1, max_length=2_000)
    dry_run: bool = False
    domain: str | None = Field(default=None, max_length=200)
    conversation_id: UUID | None = None


class CreateConversationRequest(_StrictModel):
    """Optional title for a new conversation; empty titles derive from the first question."""

    title: str | None = Field(default=None, max_length=100)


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
    # Set when the run belonged to a stored conversation; seq is None if the turn could not be saved.
    conversation_id: str | None = None
    conversation_seq: int | None = None


AgentRunEvent = (
    RunStartedEvent | ToolCallEvent | ToolResultEvent | AnswerEvent | RunFinishedEvent
)


class AgentRunResult(BaseModel):
    """Non-streaming response: every event plus the terminal summary."""

    events: list[AgentRunEvent] = Field(default_factory=list)
    finished: RunFinishedEvent


class AgentTurnToolCall(BaseModel):
    """One tool call of a stored turn, including the arguments and the result the caller saw."""

    turn: int
    tool: str
    status: ToolOutcomeStatus
    error_code: str | None = None
    duration_ms: int = 0
    query_id: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None


class AgentTurnPublic(BaseModel):
    """Stored turn: one question, its answer, and the run summary."""

    id: UUID
    seq: int
    question: str
    dry_run: bool
    domain: str | None = None
    run_id: str
    trace_id: str
    status: AgentRunStatus
    answer: str | None = None
    governance_status: GovernanceStatus
    query_ids: list[str] = Field(default_factory=list)
    tool_calls: list[AgentTurnToolCall] = Field(default_factory=list)
    usage: LLMUsage = Field(default_factory=LLMUsage)
    error: AgentToolErrorPayload | None = None
    duration_ms: int = 0
    created_at: datetime

    @property
    def error_code(self) -> str | None:
        return self.error.error_code if self.error is not None else None


class NewConversationTurn(BaseModel):
    """Runner output persisted as the next turn of a conversation."""

    question: str
    dry_run: bool = False
    domain: str | None = None
    run_id: str
    trace_id: str
    status: AgentRunStatus
    answer: str | None = None
    governance_status: GovernanceStatus
    query_ids: list[str] = Field(default_factory=list)
    tool_calls: list[AgentTurnToolCall] = Field(default_factory=list)
    usage: LLMUsage = Field(default_factory=LLMUsage)
    error: AgentToolErrorPayload | None = None
    duration_ms: int = 0


class AgentConversationPublic(BaseModel):
    """Conversation list entry; turns and their results are never loaded here."""

    id: UUID
    title: str
    created_at: datetime
    updated_at: datetime
    turn_count: int
    last_status: AgentRunStatus | None = None


class AgentConversationDetail(AgentConversationPublic):
    """A conversation with its full turn history."""

    turns: list[AgentTurnPublic] = Field(default_factory=list)


class AgentConversationPage(BaseModel):
    """Paginated list of the caller's own conversations."""

    items: list[AgentConversationPublic]
    total: int
    limit: int
    offset: int


__all__ = [
    "AgentConversationDetail",
    "AgentConversationPage",
    "AgentConversationPublic",
    "AgentRunEvent",
    "AgentRunResult",
    "AgentRunStatus",
    "AgentTurnPublic",
    "AgentTurnToolCall",
    "AnswerEvent",
    "AskRequest",
    "CreateConversationRequest",
    "GovernanceStatus",
    "LLMUsage",
    "NewConversationTurn",
    "RunFinishedEvent",
    "RunStartedEvent",
    "ToolCallEvent",
    "ToolCallSummary",
    "ToolOutcomeStatus",
    "ToolResultEvent",
]
