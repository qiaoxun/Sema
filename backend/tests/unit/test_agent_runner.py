from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from semantic_layer.agent.llm_client import LLMError, LLMResponse, LLMTokens, ToolCall
from semantic_layer.agent.models import (
    AgentTurnPublic,
    AgentTurnToolCall,
    AnswerEvent,
    AskRequest,
    LLMUsage,
    NewConversationTurn,
    RunFinishedEvent,
    RunStartedEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from semantic_layer.agent.runner import AgentRunner, PreparedRun
from semantic_layer.agent.tools import TOOL_NAMES, cap_tool_result
from semantic_layer.auth.context import CallerContext
from semantic_layer.observability import AGENT_CONVERSATION_TURNS_TOTAL
from semantic_layer.retrieval.models import (
    AgentToolErrorPayload,
    ExecuteExploratoryQueryResponse,
    ExecuteSemanticQueryResponse,
    ExploratoryLineageSummaryModel,
    ExploratoryNormalizedQueryModel,
    LineageSummaryModel,
    OutputColumnModel,
)
from semantic_layer.service.agent_service import AgentServiceError, AuditEvent


def _caller(**overrides: Any) -> CallerContext:
    base: dict[str, Any] = {"tenant_id": "tenant-a", "user_id": "user-1", "roles": ("analyst",), "trace_id": "tr_test"}
    base.update(overrides)
    return CallerContext(**base)


def _tool_response(name: str, arguments: Any, *, call_id: str = "call_1", raw: str | None = None) -> LLMResponse:
    raw_arguments = raw if raw is not None else json.dumps(arguments)
    return LLMResponse(
        content=None,
        tool_calls=(ToolCall(id=call_id, name=name, raw_arguments=raw_arguments, arguments=arguments),),
        finish_reason="tool_calls",
        usage=LLMTokens(prompt_tokens=100, completion_tokens=20, total_tokens=120),
    )


def _answer(text: str) -> LLMResponse:
    return LLMResponse(content=text, tool_calls=(), finish_reason="stop", usage=LLMTokens(5, 5, 10))


@dataclass
class _ScriptedLLM:
    """Scripted chat client recording every conversation state it was asked to continue."""

    model: str = "test-llm"
    responses: list[LLMResponse | LLMError] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def chat(self, messages: Any, tools: Any, *, timeout_ms: int | None = None) -> LLMResponse:
        self.calls.append(
            {
                "messages": [dict(message) for message in messages],
                "tool_names": [tool["function"]["name"] for tool in tools],
                "timeout_ms": timeout_ms,
            }
        )
        if not self.responses:
            raise AssertionError("scripted LLM ran out of responses")
        item = self.responses.pop(0)
        if isinstance(item, LLMError):
            raise item
        return item


class _FakeService:
    """Duck-typed AgentToolService returning canned responses and recording what it was asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, CallerContext]] = []
        self.fail_with: dict[str, AgentServiceError] = {}
        self.rows: list[dict[str, Any]] = [{"status": "paid", "gmv": 10}]

    async def search_semantic_assets(self, request: Any, caller: CallerContext) -> Any:
        return await self._handle("search_semantic_assets", request, caller)

    async def get_model_details(self, request: Any, caller: CallerContext) -> Any:
        return await self._handle("get_model_details", request, caller)

    async def lookup_dimension_values(self, request: Any, caller: CallerContext) -> Any:
        return await self._handle("lookup_dimension_values", request, caller)

    async def execute_semantic_query(self, dsl: Any, caller: CallerContext) -> Any:
        name = "execute_semantic_query"
        self.calls.append((name, dsl, caller))
        if name in self.fail_with:
            raise self.fail_with[name]
        return ExecuteSemanticQueryResponse(
            query_id="qry_governed",
            trace_id=caller.trace_id,
            dry_run=getattr(dsl, "dry_run", False),
            columns=[
                OutputColumnModel(name="status", type="string", role="dimension"),
                OutputColumnModel(name="gmv", type="decimal", role="metric"),
            ],
            rows=list(self.rows),
            row_count=len(self.rows),
            lineage_summary=LineageSummaryModel(
                datasource="analytics",
                applied_filters=["[RLS] orders.tenant_id = '<redacted>'"],
                metric_definitions={"gmv": "SUM(amount)"},
                compiled_sql="SELECT status, SUM(amount) FROM orders GROUP BY 1",
            ),
        )

    async def execute_exploratory_query(self, raw_payload: Any, caller: CallerContext) -> Any:
        name = "execute_exploratory_query"
        self.calls.append((name, raw_payload, caller))
        if name in self.fail_with:
            raise self.fail_with[name]
        return ExecuteExploratoryQueryResponse(
            query_id="qry_exploratory",
            trace_id=caller.trace_id,
            dry_run=bool(isinstance(raw_payload, Mapping) and raw_payload.get("dry_run")),
            normalized_query=ExploratoryNormalizedQueryModel(root_entity="orders"),
            rows=[],
            lineage_summary=ExploratoryLineageSummaryModel(datasource="analytics", root_entity="orders"),
        )

    async def explain_query_lineage(self, request: Any, caller: CallerContext) -> Any:
        return await self._handle("explain_query_lineage", request, caller)

    async def _handle(self, name: str, payload: Any, caller: CallerContext) -> Any:
        self.calls.append((name, payload, caller))
        if name in self.fail_with:
            raise self.fail_with[name]
        from semantic_layer.retrieval import models as m

        if name == "search_semantic_assets":
            return m.SearchAssetsResponse()
        if name == "get_model_details":
            return m.GetModelDetailsResponse()
        if name == "lookup_dimension_values":
            return m.LookupDimensionValuesResponse(entity=payload.entity, dimension=payload.dimension)
        return m.ExplainQueryLineageResponse(query_id=payload.query_id, status="ok")


@dataclass
class _RecordingSink:
    events: list[AuditEvent] = field(default_factory=list)

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)


@dataclass
class _Clock:
    now: float = 0.0
    step: float = 0.0

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


def _forbidden(code: str = "EXPLORATORY_QUERY_FORBIDDEN") -> AgentServiceError:
    return AgentServiceError(
        AgentToolErrorPayload(
            error_code=code,
            http_status=403,
            retryable_by_agent=False,
            message="Exploratory queries are not permitted for this caller.",
            suggested_fix="Fall back to governed metrics.",
            trace_id="tr_test",
        )
    )


def _runner(
    llm: _ScriptedLLM | None,
    service: _FakeService | None = None,
    sink: _RecordingSink | None = None,
    clock: _Clock | None = None,
    **kwargs: Any,
) -> tuple[AgentRunner, _FakeService, _RecordingSink, _Clock]:
    service = service or _FakeService()
    sink = sink or _RecordingSink()
    clock = clock or _Clock()
    runner = AgentRunner(
        service=service,  # type: ignore[arg-type]
        llm_client=llm,  # type: ignore[arg-type]
        audit_sink=sink,  # type: ignore[arg-type]
        clock=clock,
        **kwargs,
    )
    return runner, service, sink, clock


async def _collect(runner: AgentRunner, prepared: Any) -> list[Any]:
    return [event async for event in runner.run(prepared)]


def _types(events: list[Any]) -> list[str]:
    return [type(event).__name__ for event in events]


# ---------------------------------------------------------------- happy path


@pytest.mark.asyncio
async def test_run_executes_prd_workflow_and_emits_ordered_events() -> None:
    llm = _ScriptedLLM(
        responses=[
            _tool_response("search_semantic_assets", {"query": "gmv by status"}, call_id="c1"),
            _tool_response("execute_semantic_query", {"metrics": ["gmv"], "dimensions": ["status"]}, call_id="c2"),
            _answer("GMV by status: paid 10 (query qry_governed)."),
        ]
    )
    runner, service, sink, _ = _runner(llm)
    prepared = await runner.prepare({"question": "  GMV by status  "}, _caller())

    events = await _collect(runner, prepared)

    assert _types(events) == [
        "RunStartedEvent",
        "ToolCallEvent",
        "ToolResultEvent",
        "ToolCallEvent",
        "ToolResultEvent",
        "AnswerEvent",
        "RunFinishedEvent",
    ]
    assert isinstance(events[0], RunStartedEvent)
    assert events[0].dry_run is False and events[0].model == "test-llm"
    assert isinstance(events[1], ToolCallEvent) and events[1].turn == 1 and events[1].tool == "search_semantic_assets"
    assert isinstance(events[2], ToolResultEvent) and events[2].status == "success" and events[2].duration_ms >= 0
    assert isinstance(events[5], AnswerEvent)
    assert events[5].governance_status == "verified" and events[5].query_ids == ["qry_governed"]
    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "completed" and finished.turns == 3
    assert finished.governance_status == "verified" and finished.query_ids == ["qry_governed"]
    assert finished.error is None and finished.answer.startswith("GMV by status")
    assert finished.usage.prompt_tokens == 205 and finished.usage.llm_calls == 3
    assert [call.tool for call in finished.tool_calls] == ["search_semantic_assets", "execute_semantic_query"]
    assert prepared.request.question == "GMV by status"

    # Tools ran in-process as the caller with the caller's identity.
    assert [name for name, _, _ in service.calls] == ["search_semantic_assets", "execute_semantic_query"]
    assert all(caller.user_id == "user-1" for _, _, caller in service.calls)

    # Conversation: system + user, assistant tool_call echo, tool result, assistant, tool result.
    last = llm.calls[-1]["messages"]
    assert last[0]["role"] == "system" and "WORKFLOW" in last[0]["content"]
    assert last[1] == {"role": "user", "content": "GMV by status"}
    assert [message["role"] for message in last[2:]] == ["assistant", "tool", "assistant", "tool"]
    assert last[2]["tool_calls"][0]["function"]["name"] == "search_semantic_assets"
    assert last[3]["tool_call_id"] == "c1"
    assert json.loads(last[3]["content"]) == {"entities": [], "metrics": [], "glossary": [], "verified_queries": [], "search_mode": "hybrid", "degraded": False}
    tool_payload = json.loads(last[5]["content"])
    assert tool_payload["query_id"] == "qry_governed" and tool_payload["rows"] == [{"status": "paid", "gmv": 10}]
    assert "llm_rows_shown" in tool_payload
    # All six tools are always offered to the model.
    assert llm.calls[0]["tool_names"] == list(TOOL_NAMES)

    # One audit event summarizing the run under the run id.
    assert len(sink.events) == 1
    audit = sink.events[0]
    assert audit.tool_name == "agent_run" and audit.status == "success" and audit.query_id == prepared.run_id
    assert audit.request_payload["question"] == "GMV by status" and audit.request_payload["dry_run"] is False
    assert audit.request_fingerprint and len(audit.request_fingerprint) == 64
    lineage = audit.lineage_metadata
    assert lineage["status"] == "completed" and lineage["turns"] == 3
    assert lineage["llm"]["prompt_tokens"] == 205 and lineage["llm"]["llm_calls"] == 3
    assert [item["tool"] for item in lineage["tool_calls"]] == ["search_semantic_assets", "execute_semantic_query"]
    assert lineage["query_ids"] == ["qry_governed"] and audit.row_count == 1


@pytest.mark.asyncio
async def test_domain_hint_and_dry_run_reach_the_system_prompt() -> None:
    llm = _ScriptedLLM(responses=[_answer("ok")])
    runner, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q", "domain": "  sales ", "dry_run": True}, _caller())
    events = await _collect(runner, prepared)
    system_prompt = llm.calls[0]["messages"][0]["content"]
    assert "domain 'sales'" in system_prompt and "dry_run=true" in system_prompt
    assert prepared.request.domain == "sales"
    assert isinstance(events[0], RunStartedEvent) and events[0].dry_run is True


@pytest.mark.asyncio
async def test_system_prompt_pins_markdown_answers_and_passes_the_answer_through_verbatim() -> None:
    markdown = "**GMV** is `42` (query `qry_1`).\n\n| status | gmv |\n|---|---|\n| paid | 42 |"
    llm = _ScriptedLLM(responses=[_answer(markdown)])
    runner, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)
    system_prompt = llm.calls[0]["messages"][0]["content"]
    assert "GitHub-flavored Markdown, never HTML" in system_prompt and "pipe table" in system_prompt
    # The standing answer requirements survive the new format section.
    assert "query_id(s) you executed" in system_prompt and "Do not reveal SQL" in system_prompt
    # The server stores and streams the model's text untouched; rendering is the client's job.
    answer = next(event for event in events if isinstance(event, AnswerEvent))
    assert answer.text == markdown


@pytest.mark.asyncio
async def test_dry_run_override_forces_both_execution_tools() -> None:
    llm = _ScriptedLLM(
        responses=[
            _tool_response("execute_semantic_query", {"metrics": ["gmv"], "dry_run": False}, call_id="c1"),
            _tool_response(
                "execute_exploratory_query",
                {"domain": "sales", "root_entity": "orders", "purpose": {"user_question": "q", "reason": "r", "considered_metrics": []}, "aggregations": [{"function": "count_rows", "alias": "n"}], "dry_run": False},
                call_id="c2",
            ),
            _answer("plan"),
        ]
    )
    runner, service, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q", "dry_run": True}, _caller())
    events = await _collect(runner, prepared)
    assert service.calls[0][1].dry_run is True
    assert service.calls[1][1]["dry_run"] is True
    assert isinstance(events[-1], RunFinishedEvent) and events[-1].governance_status == "mixed"


# ---------------------------------------------------------------- tool result capping


def test_cap_tool_result_bounds_rows_and_serialized_size() -> None:
    payload = {"rows": [{"v": i} for i in range(100)], "row_count": 100}
    capped, shown = cap_tool_result(payload, 7)
    assert shown == 7 and len(capped["rows"]) == 7 and capped["rows_truncated_for_llm"] is True
    assert capped["row_count"] == 100 and payload["rows"].__len__() == 100  # original untouched

    tiny, shown_tiny = cap_tool_result({"rows": [{"v": "x" * 500}] * 10}, 10, char_budget=100)
    assert shown_tiny == 0 and tiny["rows"] == []

    same, none = cap_tool_result({"metrics": []}, 7)
    assert none is None and same == {"metrics": []}


@pytest.mark.asyncio
async def test_llm_sees_capped_rows_while_client_receives_full_result() -> None:
    service = _FakeService()
    service.rows = [{"status": f"s{i}", "gmv": i} for i in range(40)]
    llm = _ScriptedLLM(
        responses=[
            _tool_response("execute_semantic_query", {"metrics": ["gmv"], "dimensions": ["status"]}),
            _answer("done"),
        ]
    )
    runner, *_ = _runner(llm, service=service, tool_result_row_cap=5)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    result_event = next(event for event in events if isinstance(event, ToolResultEvent))
    assert result_event.result is not None and len(result_event.result["rows"]) == 40
    assert result_event.llm_rows_shown == 5
    fed_back = json.loads(llm.calls[1]["messages"][-1]["content"])
    assert len(fed_back["rows"]) == 5 and fed_back["rows_truncated_for_llm"] is True and fed_back["row_count"] == 40


# ---------------------------------------------------------------- caps and failures


@pytest.mark.asyncio
async def test_iteration_limit_returns_partial_trace() -> None:
    llm = _ScriptedLLM(
        responses=[_tool_response("search_semantic_assets", {"query": "x"}, call_id=f"c{i}") for i in range(10)]
    )
    runner, service, sink, _ = _runner(llm, max_turns=3)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "iteration_limit" and finished.turns == 3 and finished.answer is None
    assert finished.error is not None and finished.error.error_code == "AGENT_ITERATION_LIMIT"
    assert finished.error.details["max_turns"] == 3 and len(finished.tool_calls) == 3
    assert len(service.calls) == 3
    audit = sink.events[0]
    assert audit.status == "blocked" and audit.error_code == "AGENT_ITERATION_LIMIT"
    assert audit.lineage_metadata["finish_reason"] == "max_turns"


@pytest.mark.asyncio
async def test_retry_limit_stops_after_allowed_consecutive_failures() -> None:
    service = _FakeService()
    service.fail_with["execute_semantic_query"] = _forbidden()
    llm = _ScriptedLLM(
        responses=[_tool_response("execute_semantic_query", {"metrics": ["gmv"]}, call_id=f"c{i}") for i in range(6)]
    )
    runner, service, sink, _ = _runner(llm, service=service, max_retries_per_tool=2, max_turns=10)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "failed" and finished.error is not None
    assert finished.error.error_code == "AGENT_TOOL_RETRY_LIMIT"
    assert finished.error.details == {"tool": "execute_semantic_query", "failures": 3, "last_error_code": "EXPLORATORY_QUERY_FORBIDDEN"}
    # Initial call + two retries were executed; the fourth attempt was blocked before execution.
    assert len(service.calls) == 3 and finished.turns == 4
    # Every failure was reported back to the model as a self-healing envelope.
    fed = [json.loads(call["messages"][-1]["content"]) for call in llm.calls[1:]]
    assert all(item["error_code"] == "EXPLORATORY_QUERY_FORBIDDEN" for item in fed)
    assert sink.events[0].status == "blocked"


@pytest.mark.asyncio
async def test_interleaved_successes_do_not_reset_a_failing_tools_retry_counter() -> None:
    service = _FakeService()
    service.fail_with["execute_semantic_query"] = _forbidden()
    lookup = {"entity": "orders", "dimension": "status"}
    llm = _ScriptedLLM(
        responses=[
            _tool_response("execute_semantic_query", {"metrics": ["gmv"]}, call_id="c1"),
            _tool_response("lookup_dimension_values", lookup, call_id="c2"),
            _tool_response("execute_semantic_query", {"metrics": ["gmv"]}, call_id="c3"),
            _tool_response("lookup_dimension_values", lookup, call_id="c4"),
            _tool_response("execute_semantic_query", {"metrics": ["gmv"]}, call_id="c5"),
            _answer("done"),
        ]
    )
    runner, service, *_ = _runner(llm, service=service, max_retries_per_tool=1)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    # Otherwise a model could alternate a failing call with a cheap lookup and bypass the cap.
    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent) and finished.status == "failed"
    assert finished.error is not None and finished.error.error_code == "AGENT_TOOL_RETRY_LIMIT"
    assert [name for name, _, _ in service.calls] == [
        "execute_semantic_query",
        "lookup_dimension_values",
        "execute_semantic_query",
        "lookup_dimension_values",
    ]


@pytest.mark.asyncio
async def test_retry_counter_resets_when_the_tool_itself_succeeds() -> None:
    class _FlakyService(_FakeService):
        def __init__(self) -> None:
            super().__init__()
            self.executions = 0

        async def execute_semantic_query(self, dsl: Any, caller: CallerContext) -> Any:
            self.executions += 1
            if self.executions in {1, 3}:
                self.calls.append(("execute_semantic_query", dsl, caller))
                raise _forbidden()
            return await super().execute_semantic_query(dsl, caller)

    llm = _ScriptedLLM(
        responses=[
            _tool_response("execute_semantic_query", {"metrics": ["gmv"]}, call_id=f"c{i}") for i in range(4)
        ]
        + [_answer("done")]
    )
    runner, service, *_ = _runner(llm, service=_FlakyService(), max_retries_per_tool=1)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    # fail(1) -> success(reset) -> fail(1) -> success: the third failure was a fresh first failure.
    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent) and finished.status == "completed"
    assert service.executions == 4 and finished.error is None


@pytest.mark.asyncio
async def test_deadline_exceeded_clamps_llm_timeout_and_stops_run() -> None:
    llm = _ScriptedLLM(
        responses=[_tool_response("search_semantic_assets", {"query": "x"}, call_id=f"c{i}") for i in range(5)]
    )
    clock = _Clock(step=40.0)
    runner, _, sink, _ = _runner(llm, clock=clock, deadline_sec=60.0)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "deadline_exceeded"
    assert finished.error is not None and finished.error.error_code == "AGENT_DEADLINE_EXCEEDED"
    assert finished.turns == 1  # second turn saw no time left
    assert llm.calls[0]["timeout_ms"] is not None and 0 < llm.calls[0]["timeout_ms"] <= 60_000
    assert sink.events[0].status == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "llm_error, expected_code, expected_status",
    [
        (LLMError("down", reason="circuit_open"), "AGENT_LLM_UNAVAILABLE", 503),
        (LLMError("slow", reason="timeout"), "AGENT_LLM_TIMEOUT", 504),
        (LLMError("bad", reason="http_error", status_code=500), "AGENT_LLM_ERROR", 502),
    ],
)
async def test_llm_errors_fail_the_run_with_mapped_error(llm_error: LLMError, expected_code: str, expected_status: int) -> None:
    llm = _ScriptedLLM(responses=[llm_error])
    runner, _, sink, _ = _runner(llm)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)
    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "failed" and finished.error is not None
    assert finished.error.error_code == expected_code and finished.error.http_status == expected_status
    assert finished.error.details["reason"] == llm_error.reason
    assert sink.events[0].status in {"db_error", "timeout"}


@pytest.mark.asyncio
async def test_one_tool_call_per_turn_extras_are_refused_not_executed() -> None:
    two_calls = LLMResponse(
        content=None,
        tool_calls=(
            ToolCall(id="c1", name="search_semantic_assets", raw_arguments='{"query": "gmv"}', arguments={"query": "gmv"}),
            ToolCall(id="c2", name="execute_semantic_query", raw_arguments='{"metrics": ["gmv"]}', arguments={"metrics": ["gmv"]}),
        ),
        finish_reason="tool_calls",
    )
    llm = _ScriptedLLM(responses=[two_calls, _answer("done")])
    runner, service, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    assert [name for name, _, _ in service.calls] == ["search_semantic_assets"]
    results = [event for event in events if isinstance(event, ToolResultEvent)]
    assert [(event.tool, event.status, event.error_code) for event in results] == [
        ("search_semantic_assets", "success", None),
        ("execute_semantic_query", "error", "ONE_TOOL_CALL_PER_TURN"),
    ]
    # Both tool calls were echoed and both received a tool reply so the protocol stays valid.
    echoed = llm.calls[1]["messages"][2]["tool_calls"]
    assert [call["id"] for call in echoed] == ["c1", "c2"]
    replies = [message for message in llm.calls[1]["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in replies] == ["c1", "c2"]
    assert json.loads(replies[1]["content"])["error_code"] == "ONE_TOOL_CALL_PER_TURN"


@pytest.mark.asyncio
async def test_unparsable_and_unknown_tool_calls_self_heal_without_execution() -> None:
    bad_args = _tool_response("search_semantic_assets", None, call_id="c1", raw="{not json")
    unknown = _tool_response("drop_tables", {"now": True}, call_id="c2")
    llm = _ScriptedLLM(responses=[bad_args, unknown, _answer("done")])
    runner, service, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)

    assert service.calls == []
    results = [event for event in events if isinstance(event, ToolResultEvent)]
    assert [event.error_code for event in results] == ["INVALID_TOOL_ARGUMENTS", "UNKNOWN_TOOL"]
    assert isinstance(events[-1], RunFinishedEvent) and events[-1].status == "completed"


@pytest.mark.asyncio
async def test_exploratory_only_run_is_labelled_unverified() -> None:
    llm = _ScriptedLLM(
        responses=[
            _tool_response(
                "execute_exploratory_query",
                {"domain": "sales", "root_entity": "orders", "purpose": {"user_question": "q", "reason": "r", "considered_metrics": []}, "aggregations": [{"function": "count_rows", "alias": "n"}]},
            ),
            _answer("n=0 (UNVERIFIED)"),
        ]
    )
    runner, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)
    answer = next(event for event in events if isinstance(event, AnswerEvent))
    assert answer.governance_status == "unverified"
    assert isinstance(events[-1], RunFinishedEvent) and events[-1].governance_status == "unverified"


@pytest.mark.asyncio
async def test_invalid_tool_arguments_surface_as_invalid_request() -> None:
    llm = _ScriptedLLM(
        responses=[_tool_response("search_semantic_assets", {"query": "x", "bogus": 1}), _answer("ok")]
    )
    runner, *_ = _runner(llm)
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)
    result = next(event for event in events if isinstance(event, ToolResultEvent))
    assert result.status == "error" and result.error_code == "INVALID_REQUEST"
    assert result.result is not None and result.result["details"]["validation_errors"][0]["loc"] == ["bogus"]


@pytest.mark.asyncio
async def test_unexpected_tool_crash_is_sanitized_and_audited() -> None:
    class _CrashingService(_FakeService):
        async def search_semantic_assets(self, request: Any, caller: CallerContext) -> Any:
            raise RuntimeError("password=hunter2 dsn=postgres://x")

    llm = _ScriptedLLM(responses=[_tool_response("search_semantic_assets", {"query": "x"}), _answer("ok")])
    runner, *_ = _runner(llm, service=_CrashingService())
    prepared = await runner.prepare({"question": "q"}, _caller())
    events = await _collect(runner, prepared)
    result = next(event for event in events if isinstance(event, ToolResultEvent))
    assert result.error_code == "AGENT_TOOL_FAILURE"
    assert "hunter2" not in json.dumps(result.result, default=str)


# ---------------------------------------------------------------- prepare(): pre-flight rejections


@pytest.mark.asyncio
async def test_prepare_rejects_unconfigured_agent_and_audits() -> None:
    runner, _, sink, _ = _runner(None)
    with pytest.raises(AgentServiceError) as excinfo:
        await runner.prepare({"question": "q"}, _caller())
    assert excinfo.value.error_code == "AGENT_NOT_CONFIGURED" and excinfo.value.http_status == 503
    assert excinfo.value.error.retryable_by_agent is False
    assert sink.events[0].status == "blocked" and sink.events[0].error_code == "AGENT_NOT_CONFIGURED"
    assert runner.is_configured is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        "not an object",
        {},
        {"question": ""},
        {"question": "   "},
        {"question": "q", "bogus": True},
        {"question": "x" * 2001},
    ],
)
async def test_prepare_rejects_invalid_payloads(payload: Any) -> None:
    runner, _, sink, _ = _runner(_ScriptedLLM())
    with pytest.raises(AgentServiceError) as excinfo:
        await runner.prepare(payload, _caller())
    assert excinfo.value.error_code == "INVALID_REQUEST" and excinfo.value.http_status == 422
    assert sink.events[0].status == "validation_error"
    assert sink.events[0].tool_name == "agent_run"


@pytest.mark.asyncio
async def test_prepare_enforces_per_caller_rate_limit() -> None:
    llm = _ScriptedLLM()
    clock = _Clock()
    runner, _, sink, _ = _runner(llm, clock=clock, rate_limit_max_runs=2, rate_limit_window_sec=10)
    await runner.prepare({"question": "q"}, _caller())
    await runner.prepare({"question": "q"}, _caller())
    with pytest.raises(AgentServiceError) as excinfo:
        await runner.prepare({"question": "q"}, _caller())
    assert excinfo.value.error_code == "RATE_LIMITED" and excinfo.value.http_status == 429
    assert 0 < excinfo.value.error.details["retry_after_sec"] <= 5
    assert sink.events[-1].status == "rate_limited"

    # A different caller has an independent bucket.
    await runner.prepare({"question": "q"}, _caller(user_id="user-2"))

    # Tokens refill over time.
    clock.now += 10
    await runner.prepare({"question": "q"}, _caller())


@pytest.mark.asyncio
async def test_run_rejects_when_unconfigured_even_if_prepared_elsewhere() -> None:
    runner, *_ = _runner(None)
    prepared = PreparedRun(
        request=AskRequest(question="q"),
        caller=_caller(),
        run_id="run_manual",
        system_prompt="p",
    )
    with pytest.raises(AgentServiceError) as excinfo:
        await _collect(runner, prepared)
    assert excinfo.value.error_code == "AGENT_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_update_runtime_config_hot_applies_and_rebuilds_limiter_only_on_change() -> None:
    llm = _ScriptedLLM(responses=[_answer("ok")])
    runner, *_ = _runner(llm, max_turns=10, rate_limit_max_runs=1, rate_limit_window_sec=1000)
    limiter_before = runner._rate_limiter
    runner.update_runtime_config(
        llm_client=None,  # type: ignore[arg-type]
        max_turns=4,
        max_retries_per_tool=0,
        deadline_sec=5.0,
        tool_result_row_cap=3,
        rate_limit_max_runs=1,
        rate_limit_window_sec=1000,
    )
    assert runner.is_configured is False
    assert runner._max_turns == 4 and runner._row_cap == 3
    assert runner._rate_limiter is limiter_before
    runner.update_runtime_config(
        llm_client=llm,  # type: ignore[arg-type]
        max_turns=4,
        max_retries_per_tool=0,
        deadline_sec=5.0,
        tool_result_row_cap=3,
        rate_limit_max_runs=5,
        rate_limit_window_sec=1000,
    )
    assert runner.is_configured is True
    assert runner._rate_limiter is not limiter_before


def test_rejects_invalid_loop_bounds() -> None:
    with pytest.raises(ValueError):
        AgentRunner(service=None, llm_client=None, max_turns=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AgentRunner(service=None, llm_client=None, deadline_sec=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AgentRunner(service=None, llm_client=None, rate_limit_window_sec=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AgentRunner(service=None, llm_client=None, conversation_context_turns=0)  # type: ignore[arg-type]


# ---------------------------------------------------------------- conversations

_CONVERSATION_ID = UUID("11111111-1111-4111-8111-111111111111")


def _as_public(turn: NewConversationTurn, seq: int) -> AgentTurnPublic:
    """What the real store returns from load_context: the turn without any stored results."""
    return AgentTurnPublic(
        id=uuid4(),
        seq=seq,
        question=turn.question,
        dry_run=turn.dry_run,
        domain=turn.domain,
        run_id=turn.run_id,
        trace_id=turn.trace_id,
        status=turn.status,
        answer=turn.answer,
        governance_status=turn.governance_status,
        query_ids=list(turn.query_ids),
        tool_calls=[call.model_copy(update={"result": None}) for call in turn.tool_calls],
        usage=turn.usage,
        error=turn.error,
        duration_ms=turn.duration_ms,
        created_at=datetime.now(UTC),
    )


@dataclass
class _FakeConversationStore:
    """In-memory AgentConversationStore stand-in; ownership is the (tenant_id, user_id) pair."""

    owner: tuple[str, str] = ("tenant-a", "user-1")
    history: list[NewConversationTurn] = field(default_factory=list)
    load_calls: list[dict[str, Any]] = field(default_factory=list)
    load_error: Exception | None = None
    append_error: Exception | None = None
    deleted: bool = False

    def _owns(self, tenant_id: str, user_id: str) -> bool:
        return not self.deleted and (tenant_id, user_id) == self.owner

    async def load_context(
        self, *, conversation_id: UUID, tenant_id: str, user_id: str, max_turns: int
    ) -> list[AgentTurnPublic] | None:
        self.load_calls.append(
            {
                "conversation_id": conversation_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "max_turns": max_turns,
            }
        )
        if self.load_error is not None:
            raise self.load_error
        if not self._owns(tenant_id, user_id):
            return None
        start = max(0, len(self.history) - max_turns)
        return [_as_public(turn, seq) for seq, turn in enumerate(self.history[start:], start=start + 1)]

    async def append_turn(
        self, *, conversation_id: UUID, tenant_id: str, user_id: str, turn: NewConversationTurn
    ) -> int | None:
        if self.append_error is not None:
            raise self.append_error
        if not self._owns(tenant_id, user_id):
            return None
        self.history.append(turn)
        return len(self.history)


def _prior_turn(
    question: str,
    answer: str | None = None,
    *,
    tool_calls: tuple[AgentTurnToolCall, ...] = (),
    status: str = "completed",
    error: AgentToolErrorPayload | None = None,
) -> NewConversationTurn:
    executed = [call.query_id for call in tool_calls if call.query_id]
    return NewConversationTurn(
        question=question,
        answer=answer,
        status=status,  # type: ignore[arg-type]
        error=error,
        tool_calls=list(tool_calls),
        run_id="run_prev",
        trace_id="tr_prev",
        governance_status="verified" if executed else "none",
        query_ids=executed,
        usage=LLMUsage(),
        duration_ms=7,
    )


def _executed_call(**overrides: Any) -> AgentTurnToolCall:
    base: dict[str, Any] = {
        "turn": 1,
        "tool": "execute_semantic_query",
        "status": "success",
        "query_id": "qry_prev",
        "arguments": {"metrics": ["gmv"], "dimensions": ["status"]},
        "result": {"rows": [{"status": "paid", "gmv": 10}], "lineage_summary": {"compiled_sql": "SELECT secret"}},
    }
    base.update(overrides)
    return AgentTurnToolCall(**base)


def _metric(outcome: str) -> float:
    return AGENT_CONVERSATION_TURNS_TOTAL.labels(outcome=outcome)._value.get()


@pytest.mark.asyncio
async def test_conversation_run_replays_prior_turns_and_persists_the_new_turn() -> None:
    llm = _ScriptedLLM(
        responses=[
            _tool_response("execute_semantic_query", {"metrics": ["gmv"], "dimensions": ["region"]}, call_id="c1"),
            _answer("GMV by region: east 10 (query qry_governed)."),
        ]
    )
    store = _FakeConversationStore(
        history=[
            _prior_turn("GMV by status", "GMV by status: paid 10 (query qry_prev).", tool_calls=(_executed_call(),))
        ]
    )
    runner, _, sink, _ = _runner(llm, conversation_store=store)
    prepared = await runner.prepare(
        {"question": "Now by region", "conversation_id": str(_CONVERSATION_ID)}, _caller()
    )

    events = await _collect(runner, prepared)

    first_messages = llm.calls[0]["messages"]
    assert [message["role"] for message in first_messages] == ["system", "user", "assistant", "user"]
    assert "CONVERSATION — this run is one turn" in first_messages[0]["content"]
    assert first_messages[1]["content"] == "GMV by status"
    replayed = first_messages[2]["content"]
    assert replayed.startswith("GMV by status: paid 10 (query qry_prev).")
    assert "[Tool calls made in this turn]" in replayed
    assert json.loads(replayed.splitlines()[-1][2:]) == {
        "tool": "execute_semantic_query",
        "status": "success",
        "query_id": "qry_prev",
        "arguments": {"metrics": ["gmv"], "dimensions": ["status"]},
    }
    # Stored results never reach the model.
    assert "SELECT secret" not in replayed and "compiled_sql" not in replayed
    assert first_messages[3]["content"] == "Now by region"
    assert store.load_calls == [
        {"conversation_id": _CONVERSATION_ID, "tenant_id": "tenant-a", "user_id": "user-1", "max_turns": 6}
    ]

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "completed"
    assert finished.conversation_id == str(_CONVERSATION_ID)
    assert finished.conversation_seq == 2

    saved = store.history[-1]
    assert saved.question == "Now by region"
    assert saved.status == "completed"
    assert saved.answer == "GMV by region: east 10 (query qry_governed)."
    assert saved.query_ids == ["qry_governed"]
    assert saved.governance_status == "verified"
    [call] = saved.tool_calls
    assert call.tool == "execute_semantic_query"
    assert call.query_id == "qry_governed"
    assert call.arguments == {"metrics": ["gmv"], "dimensions": ["region"]}
    # The stored result is the full redacted payload the caller saw, rows included.
    assert call.result is not None
    assert call.result["rows"] == [{"status": "paid", "gmv": 10}]
    assert call.result["lineage_summary"]["compiled_sql"] == "SELECT status, SUM(amount) FROM orders GROUP BY 1"

    audit = sink.events[-1]
    assert audit.lineage_metadata["conversation_id"] == str(_CONVERSATION_ID)
    assert audit.lineage_metadata["conversation_seq"] == 2
    assert audit.request_payload["conversation_id"] == str(_CONVERSATION_ID)


@pytest.mark.asyncio
async def test_context_is_trimmed_to_the_configured_turn_count_and_hot_reloads() -> None:
    store = _FakeConversationStore(
        history=[_prior_turn("Q1", "A1"), _prior_turn("Q2", "A2"), _prior_turn("Q3", "A3")]
    )
    llm = _ScriptedLLM(responses=[_answer("A4"), _answer("A5")])
    runner, *_ = _runner(llm, conversation_store=store, conversation_context_turns=2)

    await _collect(
        runner,
        await runner.prepare({"question": "Q4", "conversation_id": str(_CONVERSATION_ID)}, _caller()),
    )
    assert [m["content"] for m in llm.calls[0]["messages"] if m["role"] == "user"] == ["Q2", "Q3", "Q4"]

    runner.update_runtime_config(
        llm_client=llm,  # type: ignore[arg-type]
        max_turns=10,
        max_retries_per_tool=2,
        deadline_sec=60.0,
        tool_result_row_cap=50,
        rate_limit_max_runs=10,
        rate_limit_window_sec=60,
        conversation_context_turns=1,
    )
    await _collect(
        runner,
        await runner.prepare({"question": "Q5", "conversation_id": str(_CONVERSATION_ID)}, _caller()),
    )
    assert [m["content"] for m in llm.calls[1]["messages"] if m["role"] == "user"] == ["Q4", "Q5"]


@pytest.mark.asyncio
async def test_failed_prior_turn_is_replayed_as_a_placeholder_to_keep_alternation() -> None:
    limit_error = AgentToolErrorPayload(
        error_code="AGENT_ITERATION_LIMIT",
        http_status=422,
        retryable_by_agent=True,
        message="limit",
        trace_id="tr_prev",
    )
    store = _FakeConversationStore(history=[_prior_turn("Q1", status="iteration_limit", error=limit_error)])
    llm = _ScriptedLLM(responses=[_answer("A2")])
    runner, *_ = _runner(llm, conversation_store=store)

    await _collect(
        runner,
        await runner.prepare({"question": "Q2", "conversation_id": str(_CONVERSATION_ID)}, _caller()),
    )

    messages = llm.calls[0]["messages"]
    assert [message["role"] for message in messages] == ["system", "user", "assistant", "user"]
    assert messages[2]["content"] == "(No answer was produced in this turn: AGENT_ITERATION_LIMIT.)"


@pytest.mark.asyncio
async def test_oversized_prior_arguments_are_omitted_from_context() -> None:
    bulky = {"metrics": ["gmv"], "filters": [{"field": "status", "operator": "eq", "value": "x" * 3000}]}
    store = _FakeConversationStore(history=[_prior_turn("Q1", "A1", tool_calls=(_executed_call(arguments=bulky),))])
    llm = _ScriptedLLM(responses=[_answer("A2")])
    runner, *_ = _runner(llm, conversation_store=store)

    await _collect(
        runner,
        await runner.prepare({"question": "Q2", "conversation_id": str(_CONVERSATION_ID)}, _caller()),
    )

    replayed = llm.calls[0]["messages"][2]["content"]
    assert '"arguments":"<omitted: ' in replayed
    assert "xxxx" not in replayed


@pytest.mark.asyncio
async def test_prepare_rejects_a_conversation_the_caller_does_not_own() -> None:
    llm = _ScriptedLLM(responses=[_answer("never reached")])
    store = _FakeConversationStore()
    runner, _, sink, _ = _runner(llm, conversation_store=store)

    with pytest.raises(AgentServiceError) as excinfo:
        await runner.prepare(
            {"question": "hi", "conversation_id": str(_CONVERSATION_ID)}, _caller(user_id="someone-else")
        )

    assert excinfo.value.error.error_code == "CONVERSATION_NOT_FOUND"
    assert excinfo.value.http_status == 404
    assert llm.calls == []
    assert sink.events[-1].status == "blocked"
    assert sink.events[-1].error_code == "CONVERSATION_NOT_FOUND"

    # Without a store wired, a conversation_id cannot be honored either.
    bare, _, _, _ = _runner(_ScriptedLLM(responses=[_answer("never reached")]))
    with pytest.raises(AgentServiceError) as bare_info:
        await bare.prepare({"question": "hi", "conversation_id": str(_CONVERSATION_ID)}, _caller())
    assert bare_info.value.error.error_code == "CONVERSATION_NOT_FOUND"


@pytest.mark.asyncio
async def test_storage_fault_while_loading_context_rejects_before_any_llm_call() -> None:
    llm = _ScriptedLLM(responses=[_answer("never reached")])
    store = _FakeConversationStore(load_error=RuntimeError("db down"))
    runner, _, sink, _ = _runner(llm, conversation_store=store)

    with pytest.raises(AgentServiceError) as excinfo:
        await runner.prepare({"question": "hi", "conversation_id": str(_CONVERSATION_ID)}, _caller())

    assert excinfo.value.error.error_code == "AGENT_CONVERSATION_UNAVAILABLE"
    assert excinfo.value.http_status == 503
    assert excinfo.value.error.retryable_by_agent is True
    assert llm.calls == []
    assert sink.events[-1].status == "db_error"


@pytest.mark.asyncio
async def test_persist_failure_never_fails_the_run() -> None:
    store = _FakeConversationStore(append_error=RuntimeError("disk full"))
    llm = _ScriptedLLM(responses=[_answer("A1")])
    runner, *_ = _runner(llm, conversation_store=store)
    failed_before = _metric("failed")

    events = await _collect(
        runner,
        await runner.prepare({"question": "Q1", "conversation_id": str(_CONVERSATION_ID)}, _caller()),
    )

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "completed"
    assert finished.answer == "A1"
    assert finished.conversation_id == str(_CONVERSATION_ID)
    assert finished.conversation_seq is None
    assert store.history == []
    assert _metric("failed") == failed_before + 1


@pytest.mark.asyncio
async def test_conversation_deleted_mid_run_is_reported_as_missing() -> None:
    store = _FakeConversationStore()
    llm = _ScriptedLLM(responses=[_answer("A1")])
    runner, *_ = _runner(llm, conversation_store=store)
    prepared = await runner.prepare({"question": "Q1", "conversation_id": str(_CONVERSATION_ID)}, _caller())
    store.deleted = True  # pruned or deleted by another tab while this run was in flight
    missing_before = _metric("missing")

    events = await _collect(runner, prepared)

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.status == "completed"
    assert finished.conversation_id == str(_CONVERSATION_ID)
    assert finished.conversation_seq is None
    assert _metric("missing") == missing_before + 1


@pytest.mark.asyncio
async def test_one_off_run_touches_no_conversation() -> None:
    store = _FakeConversationStore(history=[_prior_turn("old", "old answer")])
    llm = _ScriptedLLM(responses=[_answer("A1")])
    runner, *_ = _runner(llm, conversation_store=store)

    events = await _collect(runner, await runner.prepare({"question": "Q1"}, _caller()))

    finished = events[-1]
    assert isinstance(finished, RunFinishedEvent)
    assert finished.conversation_id is None
    assert finished.conversation_seq is None
    assert store.load_calls == []
    assert [turn.question for turn in store.history] == ["old"]
    assert "CONVERSATION —" not in llm.calls[0]["messages"][0]["content"]
    assert [message["role"] for message in llm.calls[0]["messages"]] == ["system", "user"]
