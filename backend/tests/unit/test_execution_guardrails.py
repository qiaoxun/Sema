from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import pytest

from semantic_layer.api.mcp_server import SqlRedactionMiddleware, redact_sql_response
from semantic_layer.auth.context import (
    CallerContext,
    reset_current_caller,
    set_current_caller,
)
from semantic_layer.compiler.pipeline import CompiledQuery
from semantic_layer.execution.executor import (
    QueryExecutor,
    QueryTimeoutError,
    strict_readonly_check,
)
from semantic_layer.execution.formatter import ResultFormatter


def test_formatter_drops_limit_sentinel_and_converts_values() -> None:
    result = ResultFormatter(effective_limit=2).format(
        [
            {
                "amount": Decimal("1.20"),
                "id": UUID("12345678-1234-5678-1234-567812345678"),
            },
            {"amount": Decimal("2.30")},
            {"amount": Decimal("3.40")},
        ]
    )
    assert result["rows"] == [
        {"amount": "1.20", "id": "12345678-1234-5678-1234-567812345678"},
        {"amount": "2.30"},
    ]
    assert result["is_truncated"] is True
    assert result["truncation_reason"] == "ROW_LIMIT"


def test_formatter_enforces_payload_budget_incrementally() -> None:
    result = ResultFormatter(effective_limit=10, max_payload_bytes=200).format(
        [{"value": "x" * 100}, {"value": "y" * 100}]
    )
    assert len(result["rows"]) == 1
    assert result["is_truncated"] is True
    assert result["truncation_reason"] == "PAYLOAD_SIZE_LIMIT"


def test_formatter_keeps_first_oversized_row_with_cell_truncation() -> None:
    result = ResultFormatter(effective_limit=1, max_payload_bytes=100).format(
        [{"value": "x" * 9000}]
    )
    assert result["rows"][0]["value"].endswith("...[truncated]")
    assert len(result["rows"][0]["value"]) <= 8192 + len("...[truncated]")


def test_formatter_first_row_never_exceeds_multibyte_budget() -> None:
    budget = 31
    result = ResultFormatter(effective_limit=2, max_payload_bytes=budget).format(
        [{"first": "é" * 20, "second": "z" * 20}, {"later": "x"}]
    )
    assert result["is_truncated"] is True
    assert len(result["rows"]) == 1
    assert len(json.dumps(result["rows"][0], ensure_ascii=False, separators=(",", ":")).encode()) <= budget


def test_redact_sql_response_masks_sql_fields() -> None:
    payload = {"sql": "SELECT secret", "data": [{"lineage_sql": "SELECT secret"}]}
    assert redact_sql_response(payload, can_view_compiled_sql=False) == {
        "sql": "[redacted]",
        "data": [{"lineage_sql": "[redacted]"}],
    }
    assert redact_sql_response(payload, can_view_compiled_sql=True) == payload


@pytest.mark.parametrize(
    "grant",
    [
        "ALL PRIVILEGES",
        "CREATE",
        "ALTER",
        "DROP",
        "TRUNCATE",
        "WITH GRANT OPTION",
        "WITH ADMIN OPTION",
        "SUPER",
        "REPLICATION",
        "BYPASSRLS",
        "CREATEROLE",
        "CREATEDB",
        "DBADMIN",
    ],
)
def test_strict_readonly_check_rejects_mutating_or_admin_grants(grant: str) -> None:
    with pytest.raises(PermissionError):
        strict_readonly_check([grant])


def test_strict_readonly_check_allows_read_grants() -> None:
    strict_readonly_check(["SELECT", "USAGE"])
    strict_readonly_check(["GRANT SELECT ON analytics.user_profile TO 'ro'@'%'"])
    strict_readonly_check(["GRANT SELECT ON sales.superstore TO 'ro'@'%'"])


@dataclass
class FakeAdapter:
    dialect: str
    calls: list[tuple[str, object]]
    timeout: bool = False

    async def execute(self, sql: str, params: object = ()) -> list[dict[str, object]]:
        self.calls.append((sql, params))
        if self.timeout and sql == "SELECT value":
            await asyncio.sleep(10)
        return [{"value": 1}]

    async def get_backend_id(self) -> str:
        return "backend-1"

    async def cancel(self, backend_id: str) -> None:
        self.calls.append(("CANCEL", backend_id))


@pytest.mark.asyncio
async def test_executor_sets_timeout_before_bound_query() -> None:
    adapter = FakeAdapter("mysql", [])
    executor = QueryExecutor(query_timeout_seconds=3)
    query = CompiledQuery(
        sql="SELECT value",
        bind_params=[7],
        lineage_sql="SELECT value",
        dialect="mysql",
        datasource="test",
        effective_limit=1,
        columns=[],
    )
    result = await executor.execute(query, adapter, grants=["SELECT"])
    assert result["rows"] == [{"value": 1}]
    assert adapter.calls[0] == ("SET SESSION max_execution_time = 3000", ())
    assert adapter.calls[1] == ("SELECT value", [7])


@pytest.mark.asyncio
async def test_executor_cancels_backend_and_maps_timeout() -> None:
    adapter = FakeAdapter("postgresql", [], timeout=True)
    executor = QueryExecutor(query_timeout_seconds=0.01)
    query = CompiledQuery(
        sql="SELECT value",
        bind_params=[],
        lineage_sql="SELECT value",
        dialect="postgresql",
        datasource="test",
        effective_limit=1,
        columns=[],
    )
    with pytest.raises(QueryTimeoutError) as exc_info:
        await executor.execute(query, adapter, grants=["SELECT"])
    assert exc_info.value.error_code == "QUERY_TIMEOUT"
    assert exc_info.value.http_status == 504
    assert ("CANCEL", "backend-1") in adapter.calls


@pytest.mark.asyncio
async def test_executor_preserves_timeout_when_cancellation_is_unavailable() -> None:
    adapter = FakeAdapter("postgresql", [], timeout=True)
    adapter.get_backend_id = None  # type: ignore[method-assign]
    executor = QueryExecutor(query_timeout_seconds=0.01)
    query = CompiledQuery(
        sql="SELECT value",
        bind_params=[],
        lineage_sql="SELECT value",
        dialect="postgresql",
        datasource="test",
        effective_limit=1,
        columns=[],
    )

    with pytest.raises(QueryTimeoutError) as exc_info:
        await executor.execute(query, adapter, grants=["SELECT"])

    assert exc_info.value.error_code == "QUERY_TIMEOUT"
    assert exc_info.value.http_status == 504
    assert not any(call[0] == "CANCEL" for call in adapter.calls)


@pytest.mark.asyncio
async def test_executor_preserves_timeout_when_cancellation_fails() -> None:
    adapter = FakeAdapter("postgresql", [], timeout=True)

    async def fail_cancel(_: str) -> None:
        raise RuntimeError("cancel failed")

    adapter.cancel = fail_cancel  # type: ignore[method-assign]
    executor = QueryExecutor(query_timeout_seconds=0.01)
    query = CompiledQuery(
        sql="SELECT value",
        bind_params=[],
        lineage_sql="SELECT value",
        dialect="postgresql",
        datasource="test",
        effective_limit=1,
        columns=[],
    )

    with pytest.raises(QueryTimeoutError) as exc_info:
        await executor.execute(query, adapter, grants=["SELECT"])

    assert exc_info.value.error_code == "QUERY_TIMEOUT"
    assert exc_info.value.http_status == 504


@pytest.mark.asyncio
async def test_executor_handles_client_cancellation_without_backend_id() -> None:
    adapter = FakeAdapter("postgresql", [], timeout=True)
    adapter.get_backend_id = None  # type: ignore[method-assign]
    executor = QueryExecutor(query_timeout_seconds=10)
    query = CompiledQuery(
        sql="SELECT value",
        bind_params=[],
        lineage_sql="SELECT value",
        dialect="postgresql",
        datasource="test",
        effective_limit=1,
        columns=[],
    )
    task = asyncio.create_task(executor.execute(query, adapter, grants=["SELECT"]))
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        ("postgresql", "SET LOCAL statement_timeout = '2500ms'"),
        ("mysql", "SET SESSION max_execution_time = 2500"),
        ("doris", "SET query_timeout = 2"),
    ],
)
@pytest.mark.asyncio
async def test_executor_uses_native_timeout_sql(dialect: str, expected: str) -> None:
    adapter = FakeAdapter(dialect, [])
    executor = QueryExecutor(query_timeout_seconds=2.5)
    query = CompiledQuery(
        sql="SELECT value", bind_params=[], lineage_sql="SELECT value", dialect=dialect,
        datasource="test", effective_limit=1, columns=[],
    )
    await executor.execute(query, adapter, grants=["SELECT"])
    assert (expected, ()) in adapter.calls


@pytest.mark.asyncio
async def test_strict_readonly_fails_closed_without_privilege_check() -> None:
    adapter = FakeAdapter("mysql", [])
    query = CompiledQuery(
        sql="SELECT value", bind_params=[], lineage_sql="SELECT value", dialect="mysql",
        datasource="test", effective_limit=1, columns=[],
    )
    with pytest.raises(PermissionError, match="privilege check"):
        await QueryExecutor().execute(query, adapter)
    assert adapter.calls == []


class NativeConnection:
    class Info:
        backend_pid = 42

    info = Info()

    def thread_id(self) -> int:
        return 84


@pytest.mark.asyncio
async def test_executor_prefers_native_backend_ids() -> None:
    postgres = FakeAdapter("postgresql", [])
    postgres.conn = NativeConnection()  # type: ignore[attr-defined]
    assert await QueryExecutor()._backend_id(postgres, "postgresql") == "42"
    mysql = FakeAdapter("mysql", [])
    mysql.conn = NativeConnection()  # type: ignore[attr-defined]
    assert await QueryExecutor()._backend_id(mysql, "mysql") == "84"


@pytest.mark.asyncio
async def test_doris_captures_connection_id_on_acquisition() -> None:
    adapter = FakeAdapter("doris", [])
    original_execute = adapter.execute

    async def execute(sql: str, params: object = ()) -> list[dict[str, object]]:
        if sql == "SELECT CONNECTION_ID()":
            adapter.calls.append((sql, params))
            return [{"CONNECTION_ID()": 123}]
        return await original_execute(sql, params)

    adapter.execute = execute  # type: ignore[method-assign]
    query = CompiledQuery(
        sql="SELECT value", bind_params=[], lineage_sql="SELECT value", dialect="doris",
        datasource="test", effective_limit=1, columns=[],
    )
    result = await QueryExecutor().execute(query, adapter, grants=["SELECT"])
    assert result["execution_metadata"]["backend_id"] == "123"
    assert adapter.calls[0] == ("SELECT CONNECTION_ID()", ())


@pytest.mark.parametrize("sql", ["UPDATE users SET x = 1", "WITH q AS (SELECT 1) DELETE FROM t"])
def test_sql_error_redaction_detects_non_select_statements(sql: str) -> None:
    assert redact_sql_response({"detail": sql}, can_view_compiled_sql=False) == {
        "detail": "[redacted]"
    }


@pytest.mark.asyncio
async def test_sql_redaction_middleware_serializes_hidden_and_visible_responses() -> None:
    sent: list[dict[str, object]] = []

    async def app(scope: object, receive: object, send: object) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({
            "type": "http.response.body",
            "body": json.dumps({"sql": "SELECT secret", "lineage_sql": "WITH q AS (SELECT 1) SELECT * FROM q"}).encode(),
        })

    context = CallerContext(
        tenant_id="tenant", user_id="user", can_view_compiled_sql=False, trace_id="trace"
    )
    token = set_current_caller(context)
    try:
        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        await SqlRedactionMiddleware(app)(
            {"type": "http", "path": "/mcp", "headers": []}, lambda: None, send
        )
    finally:
        reset_current_caller(token)
    assert json.loads(sent[-1]["body"]) == {
        "sql": "[redacted]", "lineage_sql": "[redacted]"
    }


@pytest.mark.asyncio
async def test_executor_fallback_cancel_formats_dialect_backend_id() -> None:
    pg_calls: list[tuple[str, object]] = []

    class FallbackPgAdapter:
        async def execute(self, sql: str, params: object = ()) -> list[dict[str, object]]:
            pg_calls.append((sql, params))
            return []

    await QueryExecutor()._cancel("postgresql", FallbackPgAdapter(), "42")
    assert pg_calls == [("SELECT pg_cancel_backend(%s)", (42,))]

    mysql_calls: list[tuple[str, object]] = []

    class FallbackMysqlAdapter:
        async def execute(self, sql: str, params: object = ()) -> list[dict[str, object]]:
            mysql_calls.append((sql, params))
            return []

    await QueryExecutor()._cancel("mysql", FallbackMysqlAdapter(), "84")
    assert mysql_calls == [("KILL QUERY 84", ())]


@pytest.mark.asyncio
async def test_executor_backend_id_falls_back_when_proxy_info_raises() -> None:
    class _BrokenProxyConn:
        @property
        def info(self) -> object:
            raise RuntimeError("MissingGreenlet")

    adapter = FakeAdapter("postgresql", [])
    adapter.conn = _BrokenProxyConn()  # type: ignore[attr-defined]
    assert await QueryExecutor()._backend_id(adapter, "postgresql") == "backend-1"
