from __future__ import annotations

import asyncio
import os
from collections.abc import Iterable, Sequence
from typing import Any

import pytest

from semantic_layer.compiler.pipeline import CompiledQuery
from semantic_layer.execution.executor import (
    QueryExecutor,
    QueryTimeoutError,
    ReadOnlyViolation,
    strict_readonly_check,
)

pytestmark = pytest.mark.integration


class SQLAlchemyAdapter:
    """Small real-driver adapter used only by the integration tests."""

    def __init__(self, dialect: str, connection: Any, control_engine: Any) -> None:
        self.dialect = dialect
        self.connection = connection
        self.control_engine = control_engine
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.cancelled_backend_ids: list[str] = []

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        bound_params = tuple(params)
        self.calls.append((sql, bound_params))
        result = await self.connection.exec_driver_sql(sql, bound_params)
        if not result.returns_rows:
            return []
        return result.mappings().all()

    async def get_backend_id(self) -> str:
        sql = {
            "postgresql": "SELECT pg_backend_pid() AS backend_id",
            "mysql": "SELECT CONNECTION_ID() AS backend_id",
            "doris": "SELECT CONNECTION_ID() AS backend_id",
        }[self.dialect]
        rows = await self.execute(sql)
        return str(rows[0]["backend_id"])

    async def get_grants(self) -> Iterable[str]:
        if self.dialect == "postgresql":
            rows = await self.execute(
                "SELECT privilege_type FROM information_schema.role_table_grants "
                "WHERE grantee = current_user"
            )
            grants = [str(row["privilege_type"]) for row in rows]
            role_rows = await self.execute(
                "SELECT rolsuper, rolcreaterole, rolcreatedb, "
                "rolreplication, rolbypassrls FROM pg_roles "
                "WHERE rolname = current_user"
            )
            if role_rows:
                role = role_rows[0]
                role_flags = {
                    "SUPER": role["rolsuper"],
                    "CREATEROLE": role["rolcreaterole"],
                    "CREATEDB": role["rolcreatedb"],
                    "REPLICATION": role["rolreplication"],
                    "BYPASSRLS": role["rolbypassrls"],
                }
                grants.extend(
                    flag for flag, enabled in role_flags.items() if bool(enabled)
                )
            return grants
        rows = await self.execute("SHOW GRANTS")
        return [str(value) for row in rows for value in row.values()]

    async def supports_doris_query_timeout(self) -> bool:
        rows = await self.execute("SHOW VARIABLES LIKE 'query_timeout'")
        return bool(rows)

    async def begin_read_only(self) -> None:
        if self.dialect == "postgresql":
            await self.connection.exec_driver_sql("BEGIN READ ONLY")

    async def cancel(self, backend_id: str) -> None:
        async with self.control_engine.connect() as control:
            if self.dialect == "postgresql":
                await control.exec_driver_sql(
                    "SELECT pg_cancel_backend(%s)", (int(backend_id),)
                )
            elif self.dialect == "mysql":
                await control.exec_driver_sql(f"KILL QUERY {int(backend_id)}")
            else:
                await control.exec_driver_sql(f"KILL QUERY {int(backend_id)}")
        self.cancelled_backend_ids.append(backend_id)
        if self.dialect in {"postgresql", "mysql"}:
            await self.connection.rollback()


def _query(dialect: str, sql: str, params: Sequence[Any] = ()) -> CompiledQuery:
    return CompiledQuery(
        sql=sql,
        bind_params=list(params),
        lineage_sql=sql,
        dialect=dialect,
        datasource="integration",
        effective_limit=10,
        columns=[],
    )


def _has_mutation_privilege(grants: Iterable[str]) -> bool:
    try:
        strict_readonly_check(grants)
    except ReadOnlyViolation:
        return True
    return False


def _is_permission_error(exc: BaseException) -> bool:
    original = getattr(exc, "orig", exc)
    code = getattr(original, "pgcode", None) or getattr(original, "sqlstate", None)
    if str(code) in {"42501", "42000", "1044", "1045", "1142", "1227"}:
        return True
    message = str(original).lower()
    return any(
        marker in message
        for marker in ("permission denied", "access denied", "not authorized", "command denied")
    )


@pytest.mark.asyncio
async def test_timeout_setup_and_bound_parameters(
    integration_database: Any, database_connection: Any, database_engine: Any
) -> None:
    adapter = SQLAlchemyAdapter(
        integration_database.dialect, database_connection, database_engine
    )
    if integration_database.dialect == "doris" and not await adapter.supports_doris_query_timeout():
        pytest.skip("deployed Doris does not expose query_timeout")
    query = _query(integration_database.dialect, "SELECT %s AS value", [37])
    result = await QueryExecutor(query_timeout_seconds=5).execute(
        query, adapter, grants=["SELECT"]
    )
    assert result["rows"] == [{"value": 37}]

    timeout_sql = {
        "postgresql": "statement_timeout",
        "mysql": "max_execution_time",
        "doris": "query_timeout",
    }[integration_database.dialect]
    timeout_calls = [sql for sql, _ in adapter.calls if timeout_sql in sql]
    assert len(timeout_calls) == 1
    query_calls = [call for call in adapter.calls if call[0] == "SELECT %s AS value"]
    assert query_calls == [("SELECT %s AS value", (37,))]


@pytest.mark.asyncio
async def test_native_timeout_is_enforced(
    integration_database: Any, database_connection: Any, database_engine: Any
) -> None:
    adapter = SQLAlchemyAdapter(
        integration_database.dialect, database_connection, database_engine
    )
    if integration_database.dialect == "doris" and not await adapter.supports_doris_query_timeout():
        pytest.skip("deployed Doris does not expose query_timeout capability")
    long_query = {
        "postgresql": "SELECT pg_sleep(2)",
        "mysql": (
            "SELECT COUNT(*) FROM information_schema.columns a "
            "JOIN information_schema.columns b JOIN information_schema.columns c"
        ),
        "doris": "SELECT SLEEP(5)",
    }[integration_database.dialect]
    with pytest.raises(QueryTimeoutError) as exc_info:
        await QueryExecutor(query_timeout_seconds=1).execute(
            _query(integration_database.dialect, long_query),
            adapter,
            grants=["SELECT"],
        )
    payload = exc_info.value.to_dict()
    assert payload["error_code"] == "QUERY_TIMEOUT"
    assert payload["http_status"] == 504
    assert adapter.cancelled_backend_ids, "native timeout must trigger backend cancellation"


@pytest.mark.asyncio
async def test_readonly_privilege_check_uses_real_account(
    integration_database: Any, database_connection: Any, database_engine: Any
) -> None:
    adapter = SQLAlchemyAdapter(
        integration_database.dialect, database_connection, database_engine
    )
    grants = list(await adapter.get_grants())
    if _has_mutation_privilege(grants):
        with pytest.raises(ReadOnlyViolation):
            await QueryExecutor().execute(
                _query(integration_database.dialect, "SELECT 1"), adapter
            )
    else:
        result = await QueryExecutor().execute(
            _query(integration_database.dialect, "SELECT 1 AS value"), adapter
        )
        assert result["rows"] == [{"value": 1}]


@pytest.mark.asyncio
async def test_opt_in_mutation_probe_uses_temporary_transaction(
    integration_database: Any, database_connection: Any, database_engine: Any
) -> None:
    """Probe mutation only when explicitly enabled by the destructive-operation policy."""
    # This probe creates, writes, and drops a temporary table. It remains opt-in
    # so the default integration suite never performs destructive operations.
    if os.environ.get("SL_TEST_MUTATION_PROBE") != "1":
        pytest.skip(
            "mutation probe disabled by deliberate destructive-operation policy; "
            "set SL_TEST_MUTATION_PROBE=1 to opt in"
        )
    if integration_database.dialect == "doris":
        pytest.skip(
            "mutation probe disabled by deliberate destructive-operation policy: "
            "Doris temporary-table mutation syntax is deployment-specific"
        )

    adapter = SQLAlchemyAdapter(
        integration_database.dialect, database_connection, database_engine
    )
    grants = list(await adapter.get_grants())
    account_declared_read_only = os.environ.get("SL_TEST_READ_ONLY") == "1"
    account_read_only = account_declared_read_only or not _has_mutation_privilege(grants)
    table_sql = {
        "postgresql": "CREATE TEMPORARY TABLE sl_test_mutation_probe (value INTEGER)",
        "mysql": "CREATE TEMPORARY TABLE sl_test_mutation_probe (value INTEGER)",
    }[integration_database.dialect]

    if account_read_only:
        with pytest.raises(Exception) as exc_info:
            await database_connection.exec_driver_sql(table_sql)
            await database_connection.exec_driver_sql(
                "INSERT INTO sl_test_mutation_probe (value) VALUES (%s)", (1,)
            )
        assert _is_permission_error(exc_info.value), (
            "a configured read-only account must reject the mutation probe, "
            f"not fail for an unrelated SQL error: {exc_info.value}"
        )
        await database_connection.rollback()
        return

    try:
        await database_connection.exec_driver_sql(table_sql)
        await database_connection.commit()
        await database_connection.exec_driver_sql(
            "INSERT INTO sl_test_mutation_probe (value) VALUES (%s)", (1,)
        )
        result = await database_connection.exec_driver_sql(
            "SELECT COUNT(*) AS row_count FROM sl_test_mutation_probe"
        )
        row = result.mappings().one()
        assert row["row_count"] == 1
    finally:
        await database_connection.rollback()

    result = await database_connection.exec_driver_sql(
        "SELECT COUNT(*) AS row_count FROM sl_test_mutation_probe"
    )
    row = result.mappings().one()
    assert row["row_count"] == 0
    await database_connection.exec_driver_sql(
        "DROP TABLE IF EXISTS sl_test_mutation_probe"
    )
    await database_connection.rollback()


@pytest.mark.asyncio
async def test_backend_id_is_captured_from_real_connection(
    integration_database: Any, database_connection: Any, database_engine: Any
) -> None:
    adapter = SQLAlchemyAdapter(
        integration_database.dialect, database_connection, database_engine
    )
    result = await QueryExecutor().execute(
        _query(integration_database.dialect, "SELECT 1 AS value"), adapter, grants=["SELECT"]
    )
    assert result["execution_metadata"]["backend_id"].isdigit()


@pytest.mark.asyncio
async def test_client_cancellation_uses_active_backend_cancel(
    integration_database: Any, database_connection: Any, database_engine: Any
) -> None:
    if integration_database.dialect == "doris":
        pytest.skip("Doris cancellation syntax varies by deployed FE version")
    adapter = SQLAlchemyAdapter(
        integration_database.dialect, database_connection, database_engine
    )
    expected_backend_id = await adapter.get_backend_id()
    long_query = {
        "postgresql": "SELECT pg_sleep(30)",
        "mysql": "SELECT SLEEP(30)",
    }[integration_database.dialect]
    task = asyncio.create_task(
        QueryExecutor(query_timeout_seconds=30).execute(
            _query(integration_database.dialect, long_query),
            adapter,
            grants=["SELECT"],
        )
    )
    await asyncio.sleep(0.25)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert adapter.cancelled_backend_ids == [expected_backend_id], (
        "client cancellation must target the running backend query"
    )
    # A fresh statement proves the connection was returned after cancellation.
    result = await QueryExecutor().execute(
        _query(integration_database.dialect, "SELECT 1 AS value"), adapter, grants=["SELECT"]
    )
    assert result["rows"]
