from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import jwt
import pytest
from httpx import ASGITransport, AsyncClient

import semantic_layer.main as main_module
from semantic_layer.agent.llm_client import LLMError, LLMResponse, LLMTokens, ToolCall
from semantic_layer.agent.runner import AgentRunner
from semantic_layer.auth.context import CallerContext
from semantic_layer.config import Settings
from semantic_layer.retrieval.models import (
    ExecuteSemanticQueryResponse,
    LineageSummaryModel,
    OutputColumnModel,
)
from semantic_layer.service.agent_service import AuditEvent

JWT_SECRET = "p" * 32


def _settings(**overrides: Any) -> Settings:
    return Settings(
        meta_db_dsn="postgresql://unused",
        master_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        jwt_secret=JWT_SECRET,
        mcp_allowed_hosts=["test", "test:*"],
        **overrides,
    )


def _auth_header(*, roles: list[str] | None = None, user_id: str = "user-1") -> dict[str, str]:
    claims: dict[str, Any] = {
        "tenant_id": "tenant-a",
        "sub": user_id,
        "roles": roles if roles is not None else ["analyst"],
        "org_scopes": ["org-east"],
        "exp": int(time.time()) + 300,
    }
    return {"Authorization": f"Bearer {jwt.encode(claims, JWT_SECRET, algorithm='HS256')}"}


@dataclass
class _ScriptedLLM:
    model: str = "test-llm"
    responses: list[LLMResponse | LLMError] = field(default_factory=list)

    async def chat(self, messages: Any, tools: Any, *, timeout_ms: int | None = None) -> LLMResponse:
        item = self.responses.pop(0)
        if isinstance(item, LLMError):
            raise item
        return item


class _ExecuteService:
    """Minimal AgentToolService stand-in: one governed execution is all the API tests need."""

    def __init__(self) -> None:
        self.executions = 0

    async def execute_semantic_query(self, dsl: Any, caller: CallerContext) -> Any:
        self.executions += 1
        return ExecuteSemanticQueryResponse(
            query_id="qry_1",
            trace_id=caller.trace_id,
            dry_run=dsl.dry_run,
            columns=[OutputColumnModel(name="gmv", type="decimal", role="metric")],
            rows=[{"gmv": 42}],
            row_count=1,
            lineage_summary=LineageSummaryModel(
                datasource="analytics",
                metric_definitions={"gmv": "SUM(amount)"},
                compiled_sql="SELECT SUM(amount) FROM orders",
            ),
        )


@dataclass
class _RecordingSink:
    events: list[AuditEvent] = field(default_factory=list)

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)


def _tool_call(name: str, arguments: dict[str, Any]) -> LLMResponse:
    return LLMResponse(
        content=None,
        tool_calls=(ToolCall(id="c1", name=name, raw_arguments=json.dumps(arguments), arguments=arguments),),
        finish_reason="tool_calls",
        usage=LLMTokens(10, 5, 15),
    )


def _happy_runner(*, runs: int = 1, **runner_kwargs: Any) -> tuple[AgentRunner, _ExecuteService, _RecordingSink]:
    llm = _ScriptedLLM(
        responses=[
            item
            for _ in range(runs)
            for item in (
                _tool_call("execute_semantic_query", {"metrics": ["gmv"], "dry_run": False}),
                LLMResponse(content="GMV is 42 (query qry_1).", tool_calls=(), finish_reason="stop"),
            )
        ]
    )
    service = _ExecuteService()
    sink = _RecordingSink()
    runner = AgentRunner(
        service=service,  # type: ignore[arg-type]
        llm_client=llm,  # type: ignore[arg-type]
        audit_sink=sink,  # type: ignore[arg-type]
        **runner_kwargs,
    )
    return runner, service, sink


def _parse_sse(body: str) -> list[dict[str, Any]]:
    frames = [frame for frame in body.split("\n\n") if frame.strip()]
    assert all(frame.startswith("data: ") for frame in frames), frames
    return [json.loads(frame[len("data: ") :]) for frame in frames]


@pytest.mark.asyncio
async def test_ask_streams_sse_events_with_no_buffering_headers() -> None:
    runner, service, sink = _happy_runner()
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "total gmv?"},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-trace-id"]

    events = _parse_sse(response.text)
    assert [event["event"] for event in events] == [
        "run_started",
        "tool_call",
        "tool_result",
        "answer",
        "run_finished",
    ]
    assert events[0]["dry_run"] is False and events[0]["model"] == "test-llm"
    assert events[1]["tool"] == "execute_semantic_query" and events[1]["arguments"] == {"metrics": ["gmv"], "dry_run": False}
    assert events[2]["status"] == "success" and events[2]["result"]["rows"] == [{"gmv": 42}]
    assert events[2]["result"]["lineage_summary"]["compiled_sql"] == "SELECT SUM(amount) FROM orders"
    assert events[3]["text"].startswith("GMV is 42") and events[3]["governance_status"] == "verified"
    assert events[4]["status"] == "completed" and events[4]["turns"] == 2 and events[4]["query_ids"] == ["qry_1"]
    assert events[4]["error"] is None

    assert service.executions == 1
    assert sink.events[0].tool_name == "agent_run" and sink.events[0].status == "success"


@pytest.mark.asyncio
async def test_ask_returns_single_json_run_without_stream_accept_header() -> None:
    runner, _, _ = _happy_runner()
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "total gmv?"},
            headers=_auth_header(),
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "x-accel-buffering" not in response.headers
    body = response.json()
    assert [event["event"] for event in body["events"]] == ["run_started", "tool_call", "tool_result", "answer", "run_finished"]
    assert body["finished"]["status"] == "completed"
    assert body["finished"]["answer"] == "GMV is 42 (query qry_1)."
    assert body["finished"]["usage"]["total_tokens"] == 15


@pytest.mark.asyncio
async def test_ask_dry_run_request_forces_execution_tools_to_dry_run() -> None:
    runner, service, _ = _happy_runner()
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "plan total gmv", "dry_run": True},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )
    events = _parse_sse(response.text)
    assert response.status_code == 200
    assert events[1]["arguments"]["dry_run"] is False  # the model asked for real execution
    assert events[2]["result"]["dry_run"] is True  # the server forced a dry run anyway
    assert events[4]["dry_run"] is True and events[4]["status"] == "completed"
    assert service.executions == 1


@pytest.mark.asyncio
async def test_ask_redacts_compiled_sql_for_callers_without_sql_visibility() -> None:
    runner, _, _ = _happy_runner()
    app = main_module.create_app(settings=_settings(hide_sql_roles=("no_sql",)), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "total gmv?"},
            headers={**_auth_header(roles=["no_sql"]), "Accept": "text/event-stream"},
        )
    events = _parse_sse(response.text)
    assert response.status_code == 200
    assert events[2]["result"]["lineage_summary"]["compiled_sql"] == "[redacted]"


@pytest.mark.asyncio
async def test_ask_json_fallback_also_redacts_compiled_sql() -> None:
    runner, _, _ = _happy_runner()
    app = main_module.create_app(settings=_settings(hide_sql_roles=("no_sql",)), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "total gmv?"},
            headers=_auth_header(roles=["no_sql"]),
        )
    body = response.json()
    result = next(event for event in body["events"] if event["event"] == "tool_result")
    assert result["result"]["lineage_summary"]["compiled_sql"] == "[redacted]"


@pytest.mark.asyncio
async def test_ask_reports_iteration_limit_with_partial_trace_over_sse() -> None:
    runner, service, sink = _happy_runner()
    runner._llm.responses = [
        _tool_call("execute_semantic_query", {"metrics": ["gmv"]}) for _ in range(10)
    ]
    runner.update_runtime_config(
        llm_client=runner._llm,
        max_turns=2,
        max_retries_per_tool=2,
        deadline_sec=60.0,
        tool_result_row_cap=50,
        rate_limit_max_runs=10,
        rate_limit_window_sec=60,
    )
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "total gmv?"},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )
    events = _parse_sse(response.text)
    finished = events[-1]
    assert response.status_code == 200
    assert finished["event"] == "run_finished" and finished["status"] == "iteration_limit"
    assert finished["error"]["error_code"] == "AGENT_ITERATION_LIMIT" and finished["error"]["trace_id"]
    assert len(finished["tool_calls"]) == 2 and service.executions == 2
    assert sink.events[0].status == "blocked"


@pytest.mark.asyncio
async def test_ask_pre_flight_failures_are_self_healing_http_errors() -> None:
    unconfigured = AgentRunner(service=_ExecuteService(), llm_client=None, audit_sink=_RecordingSink())  # type: ignore[arg-type]
    app = main_module.create_app(settings=_settings(), agent_runner=unconfigured)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        not_configured = await client.post(
            "/api/v1/agent/ask", json={"question": "q"}, headers={**_auth_header(), "Accept": "text/event-stream"}
        )
        assert not_configured.status_code == 503
        assert not_configured.headers["content-type"].startswith("application/json")
        assert not_configured.json()["error_code"] == "AGENT_NOT_CONFIGURED"
        assert not_configured.json()["retryable_by_agent"] is False

        invalid = await client.post("/api/v1/agent/ask", json={"question": "   "}, headers=_auth_header())
        assert invalid.status_code == 422 and invalid.json()["error_code"] == "INVALID_REQUEST"

        malformed = await client.post(
            "/api/v1/agent/ask", content=b"{not json", headers={**_auth_header(), "Content-Type": "application/json"}
        )
        assert malformed.status_code == 422 and malformed.json()["error_code"] == "INVALID_REQUEST"

    assert [event.error_code for event in unconfigured._audit_sink.events] == [
        "AGENT_NOT_CONFIGURED",
        "INVALID_REQUEST",
        "INVALID_REQUEST",
    ]


@pytest.mark.asyncio
async def test_ask_rate_limit_sets_retry_after_header() -> None:
    runner, _, sink = _happy_runner(runs=2, rate_limit_max_runs=1, rate_limit_window_sec=60)
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/v1/agent/ask", json={"question": "q"}, headers=_auth_header())
        assert first.status_code == 200

        second = await client.post("/api/v1/agent/ask", json={"question": "q"}, headers=_auth_header())
        assert second.status_code == 429
        assert second.headers["retry-after"] == "60"
        assert second.json()["error_code"] == "RATE_LIMITED"
        assert second.json()["details"]["retry_after_sec"] > 0

        other = await client.post("/api/v1/agent/ask", json={"question": "q"}, headers=_auth_header(user_id="user-2"))
        assert other.status_code == 200

    assert [event.status for event in sink.events] == ["success", "rate_limited", "success"]


@pytest.mark.asyncio
async def test_ask_requires_authentication_and_runner() -> None:
    runner, _, _ = _happy_runner()
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        anonymous = await client.post("/api/v1/agent/ask", json={"question": "q"})
        assert anonymous.status_code == 401

    bare_app = main_module.create_app(settings=_settings())
    async with AsyncClient(transport=ASGITransport(app=bare_app), base_url="http://test") as client:
        missing = await client.post("/api/v1/agent/ask", json={"question": "q"}, headers=_auth_header())
        assert missing.status_code == 503


@pytest.mark.asyncio
async def test_finished_event_is_always_last_even_when_llm_fails_mid_run() -> None:
    runner, _, sink = _happy_runner()
    runner._llm.responses = [
        _tool_call("execute_semantic_query", {"metrics": ["gmv"]}),
        LLMError("down", reason="circuit_open"),
    ]
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "q"},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )
    events = _parse_sse(response.text)
    assert response.status_code == 200
    assert events[-1]["event"] == "run_finished" and events[-1]["status"] == "failed"
    assert events[-1]["error"]["error_code"] == "AGENT_LLM_UNAVAILABLE"
    assert sink.events[0].status == "db_error"
