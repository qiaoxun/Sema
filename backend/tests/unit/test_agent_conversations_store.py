from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Self
from uuid import UUID, uuid4

import pytest

from semantic_layer.agent.models import AgentConversationDetail, NewConversationTurn
from semantic_layer.storage.agent_conversations import (
    TITLE_MAX_CHARS,
    AgentConversationStore,
    derive_title,
)

_CONVERSATION_ID = UUID("11111111-1111-4111-8111-111111111111")
_CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)


class _FakeCursor:
    """Canned-result cursor: every execute() pops the connection's next queued result set."""

    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn
        self.rows: list[tuple[Any, ...]] = []
        self.rowcount = -1

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: Any, params: Any = None) -> None:
        sql = " ".join(str(query).split())
        self.conn.executed.append((sql, params))
        if sql.startswith("DELETE"):
            self.rowcount = self.conn.delete_rowcount
        self.rows = self.conn.results.pop(0) if self.conn.results else []

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows.pop(0) if self.rows else None

    async def fetchall(self) -> list[tuple[Any, ...]]:
        rows, self.rows = self.rows, []
        return rows


class _FakeConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.results: list[list[tuple[Any, ...]]] = []
        self.transactions = 0
        self.delete_rowcount = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    @asynccontextmanager
    async def transaction(self):
        self.transactions += 1
        yield


class _FakePool:
    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self.conn


class _FakeMetaDB:
    def __init__(self, conn: _FakeConnection) -> None:
        self.pool = _FakePool(conn)


def _store(results: list[list[tuple[Any, ...]]] | None = None) -> tuple[AgentConversationStore, _FakeConnection]:
    conn = _FakeConnection()
    conn.results = list(results or [])
    meta_db = _FakeMetaDB(conn)
    return AgentConversationStore(meta_db=meta_db), conn  # type: ignore[arg-type]


def _conversation_row(
    conversation_id: UUID = _CONVERSATION_ID,
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "user-1",
    title: str = "",
) -> tuple[Any, ...]:
    return (conversation_id, tenant_id, user_id, title, _CREATED_AT, _CREATED_AT)


def _turn_row(seq: int, *, tool_calls: Any = None, error: Any = None) -> tuple[Any, ...]:
    return (
        uuid4(),
        _CONVERSATION_ID,
        seq,
        f"Q{seq}",
        False,
        None,
        f"run_{seq}",
        "tr_seq",
        "completed" if error is None else "failed",
        f"A{seq}",
        "verified",
        ["qry_1"],
        [
            {
                "turn": 1,
                "tool": "execute_semantic_query",
                "status": "success",
                "error_code": None,
                "duration_ms": 4,
                "query_id": "qry_1",
                "arguments": {"metrics": ["gmv"]},
                "result": {"rows": [{"gmv": 1}], "lineage_summary": {"compiled_sql": "SELECT 1"}},
            }
        ]
        if tool_calls is None
        else tool_calls,
        {"model": "llm", "total_tokens": 3},
        error,
        9,
        _CREATED_AT,
    )


def _turn(question: str = "Q2", **overrides: Any) -> NewConversationTurn:
    base: dict[str, Any] = {
        "question": question,
        "run_id": "run_2",
        "trace_id": "tr_2",
        "status": "completed",
        "answer": "A2",
        "governance_status": "verified",
        "query_ids": ["qry_1"],
    }
    base.update(overrides)
    return NewConversationTurn(**base)


def _statement(conn: _FakeConnection, fragment: str) -> tuple[str, Any]:
    matches = [(sql, params) for sql, params in conn.executed if fragment in sql]
    assert len(matches) == 1, f"expected exactly one statement containing {fragment!r}, got {conn.executed}"
    return matches[0]


# ------------------------------------------------------------------ derive_title


def test_derive_title_uses_the_first_line_and_ellipsizes() -> None:
    assert derive_title("  Monthly GMV\nby region  ") == "Monthly GMV"
    assert derive_title("x" * (TITLE_MAX_CHARS + 10)) == f"{'x' * (TITLE_MAX_CHARS - 1)}…"
    assert derive_title("   ") == "New conversation"


# ----------------------------------------------------------------------- create


@pytest.mark.asyncio
async def test_create_inserts_an_owned_row_and_prunes_to_the_cap() -> None:
    store, conn = _store(results=[[_conversation_row(title="Quarterly")]])

    created = await store.create(tenant_id="tenant-a", user_id="user-1", title="  Quarterly  ", max_per_user=5)

    assert created.id == _CONVERSATION_ID
    assert created.title == "Quarterly"
    assert created.turn_count == 0 and created.last_status is None
    insert_sql, insert_params = _statement(conn, "INSERT INTO agent_conversations")
    assert "RETURNING id, tenant_id, user_id, title, created_at, updated_at" in insert_sql
    assert insert_params[1:] == ("tenant-a", "user-1", "Quarterly")
    prune_sql, prune_params = _statement(conn, "DELETE FROM agent_conversations")
    assert "tenant_id = %s AND user_id = %s" in prune_sql
    assert "ORDER BY updated_at DESC, id DESC LIMIT %s" in prune_sql
    assert prune_params == ("tenant-a", "user-1", "tenant-a", "user-1", 5)
    assert conn.transactions == 1


@pytest.mark.asyncio
async def test_create_falls_back_to_the_default_cap_and_clamps_it_upwards() -> None:
    # Each create consumes two result sets: the INSERT's RETURNING row and the prune's (empty) result.
    store, conn = _store(results=[[_conversation_row()], [], [_conversation_row()], []])

    await store.create(tenant_id="tenant-a", user_id="user-1")
    await store.create(tenant_id="tenant-a", user_id="user-1", max_per_user=0)

    prune_params = [params for sql, params in conn.executed if sql.startswith("DELETE")]
    assert [params[-1] for params in prune_params] == [50, 1]


# ------------------------------------------------------------------------ list


@pytest.mark.asyncio
async def test_list_conversations_scopes_counts_and_clamps_pagination() -> None:
    list_row = (*_conversation_row(title="First"), 3, "completed")
    store, conn = _store(results=[[(7,)], [list_row]])

    page = await store.list_conversations(tenant_id="tenant-a", user_id="user-1", limit=500, offset=-2)

    assert page.total == 7
    assert page.limit == 100 and page.offset == 0
    assert [item.title for item in page.items] == ["First"]
    assert page.items[0].turn_count == 3 and page.items[0].last_status == "completed"
    count_sql, count_params = _statement(conn, "SELECT COUNT(*) FROM agent_conversations")
    assert count_sql.endswith("WHERE tenant_id = %s AND user_id = %s")
    assert count_params == ("tenant-a", "user-1")
    list_sql, list_params = _statement(conn, "LEFT JOIN agent_conversation_turns")
    assert "WHERE c.tenant_id = %s AND c.user_id = %s" in list_sql
    assert "ORDER BY c.updated_at DESC, c.id DESC" in list_sql
    assert "LIMIT %s OFFSET %s" in list_sql
    assert list_params == ("tenant-a", "user-1", 100, 0)
    # Summaries never touch the turn payloads.
    assert "tool_calls" not in list_sql and "result" not in list_sql


# ------------------------------------------------------------------------- get


@pytest.mark.asyncio
async def test_get_conversation_hides_foreign_conversations_without_loading_turns() -> None:
    store, conn = _store(results=[[]])

    detail = await store.get_conversation(conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-2")

    assert detail is None
    select_sql, select_params = _statement(conn, "FROM agent_conversations")
    assert select_sql.startswith("SELECT id, tenant_id, user_id, title, created_at, updated_at")
    assert select_sql.endswith("WHERE id = %s AND tenant_id = %s AND user_id = %s")
    assert select_params == (_CONVERSATION_ID, "tenant-a", "user-2")
    assert "FOR UPDATE" not in select_sql
    assert all("agent_conversation_turns" not in sql for sql, _ in conn.executed)


@pytest.mark.asyncio
async def test_get_conversation_returns_the_thread_with_stored_results() -> None:
    store, conn = _store(results=[[_conversation_row(title="Thread")], [_turn_row(1), _turn_row(2)]])

    detail = await store.get_conversation(conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-1")

    assert isinstance(detail, AgentConversationDetail)
    assert detail.title == "Thread"
    assert detail.turn_count == 2 and detail.last_status == "completed"
    assert [turn.seq for turn in detail.turns] == [1, 2]
    assert [turn.question for turn in detail.turns] == ["Q1", "Q2"]
    call = detail.turns[0].tool_calls[0]
    assert call.tool == "execute_semantic_query" and call.query_id == "qry_1"
    assert call.arguments == {"metrics": ["gmv"]}
    assert call.result is not None
    assert call.result["rows"] == [{"gmv": 1}]
    turns_sql, turns_params = _statement(conn, "FROM agent_conversation_turns WHERE conversation_id")
    assert turns_sql.endswith("ORDER BY seq ASC")
    assert turns_params == (_CONVERSATION_ID,)


@pytest.mark.asyncio
async def test_get_conversation_tolerates_malformed_stored_payloads() -> None:
    broken_calls = [
        "not-a-dict",
        {"tool": "execute_semantic_query", "result": {"rows": []}},  # missing turn/status
        {"turn": 1, "tool": "lookup_dimension_values", "status": "success", "arguments": {"entity": "orders"}},
    ]
    store, _ = _store(
        results=[[_conversation_row()], [_turn_row(1, tool_calls=broken_calls, error={"unexpected": "shape"})]]
    )

    detail = await store.get_conversation(conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-1")

    assert isinstance(detail, AgentConversationDetail)
    [turn] = detail.turns
    assert turn.status == "failed"
    assert turn.error is None  # an error payload that no longer validates is dropped, not fatal
    assert [call.tool for call in turn.tool_calls] == ["lookup_dimension_values"]


# ---------------------------------------------------------------------- delete


@pytest.mark.asyncio
async def test_delete_conversation_is_owner_scoped_and_reports_the_rowcount() -> None:
    conn_with_row, conn_without = _FakeConnection(), _FakeConnection()
    conn_with_row.delete_rowcount, conn_without.delete_rowcount = 1, 0
    store, _ = _store()
    store._db = _FakeMetaDB(conn_with_row)  # type: ignore[assignment]

    assert await store.delete_conversation(conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-1") is True
    store._db = _FakeMetaDB(conn_without)  # type: ignore[assignment]
    assert await store.delete_conversation(conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-2") is False

    delete_sql, delete_params = _statement(conn_with_row, "DELETE FROM agent_conversations")
    assert delete_sql.endswith("WHERE id = %s AND tenant_id = %s AND user_id = %s")
    assert delete_params == (_CONVERSATION_ID, "tenant-a", "user-1")


# ----------------------------------------------------------------- load_context


@pytest.mark.asyncio
async def test_load_context_is_none_for_a_foreign_conversation() -> None:
    store, conn = _store(results=[[]])

    loaded = await store.load_context(
        conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-2", max_turns=6
    )

    assert loaded is None
    assert all("agent_conversation_turns" not in sql for sql, _ in conn.executed)


@pytest.mark.asyncio
async def test_load_context_returns_the_latest_turns_chronologically_without_results() -> None:
    store, conn = _store(results=[[_conversation_row()], [_turn_row(3), _turn_row(2)]])

    loaded = await store.load_context(
        conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-1", max_turns=2
    )

    assert loaded is not None
    assert [turn.seq for turn in loaded] == [2, 3]
    assert all(turn.tool_calls[0].result is None for turn in loaded)
    assert all(turn.tool_calls[0].arguments == {"metrics": ["gmv"]} for turn in loaded)
    _, context_params = _statement(conn, "ORDER BY seq DESC LIMIT %s")
    assert context_params == (_CONVERSATION_ID, 2)


# ----------------------------------------------------------------- append_turn


@pytest.mark.asyncio
async def test_append_turn_locks_the_conversation_computes_seq_and_fills_the_title() -> None:
    store, conn = _store(
        results=[[_conversation_row(title="")], [(4,)], [(5,)]]
    )

    seq = await store.append_turn(
        conversation_id=_CONVERSATION_ID,
        tenant_id="tenant-a",
        user_id="user-1",
        turn=_turn(question="GMV by region\nsecond line"),
    )

    assert seq == 5
    assert conn.transactions == 1
    _, lock_params = _statement(conn, "FOR UPDATE")
    assert lock_params == (_CONVERSATION_ID, "tenant-a", "user-1")
    _statement(conn, "SELECT COALESCE(MAX(seq), 0)")
    insert_sql, insert_params = _statement(conn, "INSERT INTO agent_conversation_turns")
    assert "RETURNING seq" in insert_sql
    assert insert_params[1:4] == (_CONVERSATION_ID, 5, "GMV by region\nsecond line")
    assert json.loads(insert_params[11]) == ["qry_1"]
    assert json.loads(insert_params[12]) == []
    assert insert_params[14] is None
    assert insert_params[15] == 0
    title_sql, title_params = _statement(conn, "UPDATE agent_conversations SET title")
    assert "CASE WHEN title = '' THEN %s ELSE title END, updated_at = now()" in title_sql
    assert title_params == ("GMV by region", _CONVERSATION_ID)


@pytest.mark.asyncio
async def test_append_turn_serializes_tool_calls_with_their_results() -> None:
    from semantic_layer.agent.models import AgentTurnToolCall

    store, conn = _store(results=[[_conversation_row(title="Named")], [(0,)], [(1,)]])
    call = AgentTurnToolCall(
        turn=1,
        tool="execute_semantic_query",
        status="success",
        query_id="qry_1",
        arguments={"metrics": ["gmv"]},
        result={"rows": [{"gmv": 2}]},
    )

    seq = await store.append_turn(
        conversation_id=_CONVERSATION_ID,
        tenant_id="tenant-a",
        user_id="user-1",
        turn=_turn(tool_calls=[call], error=None),
    )

    assert seq == 1
    _, insert_params = _statement(conn, "INSERT INTO agent_conversation_turns")
    stored_calls = json.loads(insert_params[12])
    assert stored_calls == [
        {
            "turn": 1,
            "tool": "execute_semantic_query",
            "status": "success",
            "error_code": None,
            "duration_ms": 0,
            "query_id": "qry_1",
            "arguments": {"metrics": ["gmv"]},
            "result": {"rows": [{"gmv": 2}]},
        }
    ]
    assert insert_params[14] is None  # no error payload


@pytest.mark.asyncio
async def test_append_turn_is_none_when_the_conversation_is_not_owned() -> None:
    store, conn = _store(results=[[]])

    seq = await store.append_turn(
        conversation_id=_CONVERSATION_ID, tenant_id="tenant-a", user_id="user-2", turn=_turn()
    )

    assert seq is None
    assert all("INSERT" not in sql for sql, _ in conn.executed)
