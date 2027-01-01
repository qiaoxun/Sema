from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from httpx import ASGITransport, AsyncClient

import semantic_layer.main as main_module
from semantic_layer.agent.llm_client import LLMError, LLMResponse, LLMTokens, ToolCall
from semantic_layer.agent.models import (
    AgentConversationDetail,
    AgentConversationPage,
    AgentConversationPublic,
    AgentTurnPublic,
    AgentTurnToolCall,
    LLMUsage,
    NewConversationTurn,
)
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
    calls: list[list[dict[str, Any]]] = field(default_factory=list)

    async def chat(self, messages: Any, tools: Any, *, timeout_ms: int | None = None) -> LLMResponse:
        self.calls.append([dict(message) for message in messages])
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


# ------------------------------------------------------------------ conversations

_UNKNOWN_CONVERSATION = UUID("99999999-9999-4999-8999-999999999999")


def _public_turn(turn: NewConversationTurn, seq: int, *, with_results: bool) -> AgentTurnPublic:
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
        tool_calls=[
            call.model_copy(update={"result": call.result if with_results else None})
            for call in turn.tool_calls
        ],
        usage=turn.usage,
        error=turn.error,
        duration_ms=turn.duration_ms,
        created_at=datetime.now(UTC),
    )


@dataclass
class _FakeConversationStore:
    """In-memory AgentConversationStore; rows are scoped to the (tenant_id, user_id) that created them."""

    rows: dict[UUID, AgentConversationPublic] = field(default_factory=dict)
    owners: dict[UUID, tuple[str, str]] = field(default_factory=dict)
    turns: dict[UUID, list[NewConversationTurn]] = field(default_factory=dict)
    caps: list[int] = field(default_factory=list)
    fail_with: Exception | None = None

    def _owned(self, conversation_id: UUID, tenant_id: str, user_id: str) -> AgentConversationPublic | None:
        row = self.rows.get(conversation_id)
        if row is None or self.owners.get(conversation_id) != (tenant_id, user_id):
            return None
        return row

    def _summary(self, conversation_id: UUID) -> AgentConversationPublic:
        turns = self.turns.get(conversation_id, [])
        return self.rows[conversation_id].model_copy(
            update={"turn_count": len(turns), "last_status": turns[-1].status if turns else None}
        )

    async def create(
        self, *, tenant_id: str, user_id: str, title: str | None = None, max_per_user: int = 50
    ) -> AgentConversationPublic:
        if self.fail_with is not None:
            raise self.fail_with
        self.caps.append(max_per_user)
        row = AgentConversationPublic(
            id=uuid4(), title=(title or "").strip(), created_at=datetime.now(UTC), updated_at=datetime.now(UTC), turn_count=0
        )
        self.rows[row.id] = row
        self.owners[row.id] = (tenant_id, user_id)
        return row

    async def list_conversations(
        self, *, tenant_id: str, user_id: str, limit: int = 20, offset: int = 0
    ) -> AgentConversationPage:
        if self.fail_with is not None:
            raise self.fail_with
        owned = sorted(
            (
                self._summary(cid)
                for cid, owner in self.owners.items()
                if owner == (tenant_id, user_id)
            ),
            key=lambda item: item.updated_at,
            reverse=True,
        )
        return AgentConversationPage(items=owned[offset : offset + limit], total=len(owned), limit=limit, offset=offset)

    async def get_conversation(
        self, *, conversation_id: UUID, tenant_id: str, user_id: str
    ) -> AgentConversationDetail | None:
        if self.fail_with is not None:
            raise self.fail_with
        if self._owned(conversation_id, tenant_id, user_id) is None:
            return None
        turns = self.turns.get(conversation_id, [])
        return AgentConversationDetail(
            **self._summary(conversation_id).model_dump(),
            turns=[_public_turn(turn, seq, with_results=True) for seq, turn in enumerate(turns, start=1)],
        )

    async def delete_conversation(self, *, conversation_id: UUID, tenant_id: str, user_id: str) -> bool:
        if self.fail_with is not None:
            raise self.fail_with
        if self._owned(conversation_id, tenant_id, user_id) is None:
            return False
        self.rows.pop(conversation_id)
        self.owners.pop(conversation_id, None)
        self.turns.pop(conversation_id, None)
        return True

    async def load_context(
        self, *, conversation_id: UUID, tenant_id: str, user_id: str, max_turns: int
    ) -> list[AgentTurnPublic] | None:
        if self.fail_with is not None:
            raise self.fail_with
        if self._owned(conversation_id, tenant_id, user_id) is None:
            return None
        turns = self.turns.get(conversation_id, [])
        start = max(0, len(turns) - max_turns)
        return [
            _public_turn(turn, seq, with_results=False)
            for seq, turn in enumerate(turns[start:], start=start + 1)
        ]

    async def append_turn(
        self, *, conversation_id: UUID, tenant_id: str, user_id: str, turn: NewConversationTurn
    ) -> int | None:
        if self.fail_with is not None:
            raise self.fail_with
        if self._owned(conversation_id, tenant_id, user_id) is None:
            return None
        self.turns.setdefault(conversation_id, []).append(turn)
        self.rows[conversation_id] = self._summary(conversation_id).model_copy(
            update={
                "title": self.rows[conversation_id].title or turn.question[:60],
                "updated_at": datetime.now(UTC),
            }
        )
        return len(self.turns[conversation_id])


async def _seed_turn(store: _FakeConversationStore, conversation_id: UUID) -> None:
    await store.append_turn(
        conversation_id=conversation_id,
        tenant_id="tenant-a",
        user_id="user-1",
        turn=NewConversationTurn(
            question="total gmv?",
            answer="GMV is 42 (query qry_1).",
            run_id="run_1",
            trace_id="tr_1",
            status="completed",
            governance_status="verified",
            query_ids=["qry_1"],
            tool_calls=[
                AgentTurnToolCall(
                    turn=1,
                    tool="execute_semantic_query",
                    status="success",
                    query_id="qry_1",
                    arguments={"metrics": ["gmv"]},
                    result={
                        "rows": [{"gmv": 42}],
                        "lineage_summary": {"compiled_sql": "SELECT SUM(amount) FROM orders"},
                    },
                )
            ],
            usage=LLMUsage(),
            duration_ms=12,
        ),
    )


@pytest.mark.asyncio
async def test_conversations_are_private_to_their_owner() -> None:
    store = _FakeConversationStore()
    app = main_module.create_app(settings=_settings(), conversation_store=store)  # type: ignore[arg-type]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/v1/agent/conversations", json={}, headers=_auth_header())
        assert created.status_code == 201
        conversation = created.json()
        assert conversation["title"] == ""
        assert conversation["turn_count"] == 0 and conversation["last_status"] is None
        conversation_id = conversation["id"]

        listed = await client.get("/api/v1/agent/conversations", headers=_auth_header())
        assert listed.status_code == 200
        assert listed.json() == {"items": [conversation], "total": 1, "limit": 20, "offset": 0}

        fetched = await client.get(f"/api/v1/agent/conversations/{conversation_id}", headers=_auth_header())
        assert fetched.status_code == 200
        assert fetched.json()["turns"] == []
        assert fetched.headers["x-trace-id"]

        # Another user of the same tenant cannot list, see, or delete it — the answer is
        # indistinguishable from an id that never existed.
        stranger = _auth_header(user_id="user-2")
        assert (await client.get("/api/v1/agent/conversations", headers=stranger)).json()["items"] == []
        hidden = await client.get(f"/api/v1/agent/conversations/{conversation_id}", headers=stranger)
        assert hidden.status_code == 404
        assert hidden.json()["error_code"] == "CONVERSATION_NOT_FOUND"
        forbidden = await client.delete(f"/api/v1/agent/conversations/{conversation_id}", headers=stranger)
        assert forbidden.status_code == 404

        deleted = await client.delete(f"/api/v1/agent/conversations/{conversation_id}", headers=_auth_header())
        assert deleted.status_code == 204
        assert deleted.content == b""
        gone = await client.get(f"/api/v1/agent/conversations/{conversation_id}", headers=_auth_header())
        assert gone.status_code == 404
        assert gone.json()["details"] == {"conversation_id": conversation_id}


@pytest.mark.asyncio
async def test_get_conversation_reredacts_stored_results_for_the_current_caller() -> None:
    store = _FakeConversationStore()
    seeded = await store.create(tenant_id="tenant-a", user_id="user-1", title="GMV")
    await _seed_turn(store, seeded.id)
    app = main_module.create_app(
        settings=_settings(hide_sql_roles=("no_sql",)), conversation_store=store  # type: ignore[arg-type]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        masked = await client.get(f"/api/v1/agent/conversations/{seeded.id}", headers=_auth_header(roles=["no_sql"]))
        visible = await client.get(f"/api/v1/agent/conversations/{seeded.id}", headers=_auth_header())

    detail = masked.json()
    assert detail["title"] == "GMV"
    assert detail["turn_count"] == 1 and detail["last_status"] == "completed"
    [turn] = detail["turns"]
    assert turn["seq"] == 1 and turn["question"] == "total gmv?" and turn["answer"] == "GMV is 42 (query qry_1)."
    [call] = turn["tool_calls"]
    # The capability was revoked after the turn ran: the stored SQL is masked again on read.
    assert call["result"]["lineage_summary"]["compiled_sql"] == "[redacted]"
    assert call["result"]["rows"] == [{"gmv": 42}]
    assert call["arguments"] == {"metrics": ["gmv"]} and call["query_id"] == "qry_1"
    assert visible.json()["turns"][0]["tool_calls"][0]["result"]["lineage_summary"]["compiled_sql"] == (
        "SELECT SUM(amount) FROM orders"
    )


@pytest.mark.asyncio
async def test_conversation_endpoints_require_a_store_and_map_storage_faults_to_503() -> None:
    bare_app = main_module.create_app(settings=_settings())
    async with AsyncClient(transport=ASGITransport(app=bare_app), base_url="http://test") as client:
        missing = await client.post("/api/v1/agent/conversations", json={}, headers=_auth_header())
        assert missing.status_code == 503

    store = _FakeConversationStore(fail_with=RuntimeError("db down"))
    app = main_module.create_app(settings=_settings(), conversation_store=store)  # type: ignore[arg-type]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = [
            await client.post("/api/v1/agent/conversations", json={}, headers=_auth_header()),
            await client.get("/api/v1/agent/conversations", headers=_auth_header()),
            await client.get(f"/api/v1/agent/conversations/{_UNKNOWN_CONVERSATION}", headers=_auth_header()),
            await client.delete(f"/api/v1/agent/conversations/{_UNKNOWN_CONVERSATION}", headers=_auth_header()),
        ]

    for response in responses:
        assert response.status_code == 503
        assert response.json()["error_code"] == "AGENT_CONVERSATION_UNAVAILABLE"
        assert response.json()["retryable_by_agent"] is True
        assert "db down" not in response.text


@pytest.mark.asyncio
async def test_conversation_endpoints_require_authentication() -> None:
    app = main_module.create_app(settings=_settings(), conversation_store=_FakeConversationStore())  # type: ignore[arg-type]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        anonymous = [
            await client.post("/api/v1/agent/conversations", json={}),
            await client.get("/api/v1/agent/conversations"),
            await client.get(f"/api/v1/agent/conversations/{_UNKNOWN_CONVERSATION}"),
            await client.delete(f"/api/v1/agent/conversations/{_UNKNOWN_CONVERSATION}"),
        ]

    assert [response.status_code for response in anonymous] == [401, 401, 401, 401]


@pytest.mark.asyncio
async def test_create_conversation_applies_the_live_per_user_cap_and_validates_the_title() -> None:
    store = _FakeConversationStore()
    app = main_module.create_app(
        settings=_settings(agent_conversation_max_per_user=7), conversation_store=store  # type: ignore[arg-type]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        named = await client.post(
            "/api/v1/agent/conversations", json={"title": "  Quarterly review  "}, headers=_auth_header()
        )
        assert named.status_code == 201
        assert named.json()["title"] == "Quarterly review"

        too_long = await client.post(
            "/api/v1/agent/conversations", json={"title": "x" * 101}, headers=_auth_header()
        )
        assert too_long.status_code == 422

        # A hot settings change swaps app.state.settings; the endpoint reads the cap from it.
        app.state.settings = _settings(agent_conversation_max_per_user=3)
        unnamed = await client.post("/api/v1/agent/conversations", json={}, headers=_auth_header())
        assert unnamed.status_code == 201

    assert store.caps == [7, 3]


@pytest.mark.asyncio
async def test_ask_with_conversation_id_replays_context_and_saves_the_turn() -> None:
    store = _FakeConversationStore()
    seeded = await store.create(tenant_id="tenant-a", user_id="user-1")
    await _seed_turn(store, seeded.id)
    runner, _, _ = _happy_runner(conversation_store=store)
    app = main_module.create_app(
        settings=_settings(), agent_runner=runner, conversation_store=store  # type: ignore[arg-type]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/ask",
            json={"question": "and by region?", "conversation_id": str(seeded.id)},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )
        assert response.status_code == 200
        events = _parse_sse(response.text)
        finished = events[-1]
        assert finished["event"] == "run_finished"
        assert finished["status"] == "completed"
        assert finished["conversation_id"] == str(seeded.id)
        assert finished["conversation_seq"] == 2

        # The stored turn is immediately visible to the client that refetches the thread.
        detail = await client.get(f"/api/v1/agent/conversations/{seeded.id}", headers=_auth_header())
        assert detail.status_code == 200
        assert detail.json()["turn_count"] == 2
        assert [turn["question"] for turn in detail.json()["turns"]] == ["total gmv?", "and by region?"]
        assert detail.json()["turns"][1]["tool_calls"][0]["query_id"] == "qry_1"

    # The prior turn was replayed to the model ahead of the new question.
    assert [message["role"] for message in runner._llm.calls[0]] == ["system", "user", "assistant", "user"]
    assert runner._llm.calls[0][2]["content"].startswith("GMV is 42 (query qry_1).")
    assert runner._llm.calls[0][3]["content"] == "and by region?"


@pytest.mark.asyncio
async def test_ask_with_unknown_conversation_id_is_rejected_before_streaming() -> None:
    runner, _, _ = _happy_runner(conversation_store=_FakeConversationStore())
    app = main_module.create_app(settings=_settings(), agent_runner=runner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        malformed = await client.post(
            "/api/v1/agent/ask",
            json={"question": "q", "conversation_id": "not-a-uuid"},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )
        assert malformed.status_code == 422
        assert malformed.json()["error_code"] == "INVALID_REQUEST"

        unknown = await client.post(
            "/api/v1/agent/ask",
            json={"question": "q", "conversation_id": str(_UNKNOWN_CONVERSATION)},
            headers={**_auth_header(), "Accept": "text/event-stream"},
        )
        assert unknown.status_code == 404
        assert unknown.headers["content-type"].startswith("application/json")
        assert unknown.json()["error_code"] == "CONVERSATION_NOT_FOUND"
        assert unknown.json()["retryable_by_agent"] is False

    assert runner._llm.calls == []
