from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from semantic_layer.compiler.pipeline import CompiledQuery
from semantic_layer.execution.formatter import MAX_PAYLOAD_BYTES, ResultFormatter
from semantic_layer.observability import WAREHOUSE_EXEC_DURATION_SECONDS

Dialect = Literal["postgresql", "mysql", "doris"]
SYSTEM_MAX_LIMIT = 5_000
MAX_CLEANUP_SECONDS = 2.0
_logger = logging.getLogger(__name__)


class QueryTimeoutError(Exception):
    """Structured timeout error safe to expose to API clients."""

    error_code = "QUERY_TIMEOUT"
    http_status = 504
    status_code = 504
    retryable = True

    def __init__(self, message: str = "Query execution timed out") -> None:
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict[str, object]:
        return {
            "error_code": self.error_code,
            "http_status": self.http_status,
            "retryable_by_agent": self.retryable,
            "message": self.message,
        }


class ReadOnlyViolation(PermissionError):
    """The datasource account has a mutating or administrative privilege."""


class CancellationError(RuntimeError):
    """Cancellation could not be performed with the configured adapter."""

    error_code = "CANCELLATION_UNAVAILABLE"

    def to_dict(self) -> dict[str, str]:
        return {"error_code": self.error_code, "message": str(self)}


@runtime_checkable
class AsyncSQLAdapter(Protocol):
    """Small adapter seam implemented by async SQLAlchemy-compatible drivers."""

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any: ...


@dataclass(frozen=True, slots=True)
class ExecutionMetadata:
    backend_id: str | None
    effective_limit: int
    requested_rows: int


_FORBIDDEN_GRANTS = (
    "ALL PRIVILEGES",
    "INSERT",
    "UPDATE",
    "DELETE",
    "CREATE",
    "ALTER",
    "DROP",
    "TRUNCATE",
    "GRANT OPTION",
    "ADMIN OPTION",
    "SUPER",
    "FILE",
    "PROCESS",
    "RELOAD",
    "SHUTDOWN",
    "REPLICATION",
    "BYPASSRLS",
    "CREATEROLE",
    "CREATEDB",
    "DBADMIN",
    "SECURITYADMIN",
    "SYSADMIN",
    "ACCOUNTADMIN",
)
_FORBIDDEN_GRANTS_RE = re.compile(rf"\b(?:{'|'.join(_FORBIDDEN_GRANTS)})\b")


def strict_readonly_check(grants: Iterable[str]) -> None:
    """Reject privileges that could mutate or administer the datasource."""
    for grant in grants:
        normalized = str(grant).upper()
        if _FORBIDDEN_GRANTS_RE.search(normalized):
            raise ReadOnlyViolation("Datasource credentials are not read-only")


def _rows_from_result(result: Any) -> list[Mapping[str, Any]]:
    if result is None:
        return []
    if hasattr(result, "mappings"):
        result = result.mappings()
    rows: list[Mapping[str, Any]] = []
    for row in result:
        mapping = getattr(row, "_mapping", row)
        if not isinstance(mapping, Mapping):
            raise TypeError("database adapter must return mapping rows")
        rows.append(mapping)
    return rows


def _is_database_timeout(exc: BaseException) -> bool:
    """Recognize native timeout errors without treating arbitrary DB errors as timeouts."""
    original = getattr(exc, "orig", exc)
    code = getattr(original, "pgcode", None) or getattr(original, "sqlstate", None)
    if str(code) == "57014":
        return True
    errno = getattr(original, "errno", None)
    if str(errno) in {"3024", "1317"}:
        return True
    message = str(original).lower()
    return any(
        marker in message
        for marker in (
            "statement timeout",
            "canceling statement due to user request",
            "max_execution_time exceeded",
            "query execution was interrupted",
            "query timeout",
        )
    )


class QueryExecutor:
    """Execute a compiled read query with dialect timeout and cancellation guards."""

    def __init__(
        self,
        *,
        query_timeout_seconds: float = 30.0,
        max_payload_bytes: int = MAX_PAYLOAD_BYTES,
        strict_readonly: bool = True,
    ) -> None:
        if query_timeout_seconds <= 0 or query_timeout_seconds > 86_400:
            raise ValueError("query_timeout_seconds must be between 0 and 86400")
        if not 1 <= max_payload_bytes <= MAX_PAYLOAD_BYTES:
            raise ValueError(
                f"max_payload_bytes must be between 1 and {MAX_PAYLOAD_BYTES}"
            )
        self.query_timeout_seconds = query_timeout_seconds
        self.max_payload_bytes = max_payload_bytes
        self.strict_readonly = strict_readonly

    async def execute(
        self,
        compiled_query: CompiledQuery,
        adapter: AsyncSQLAdapter,
        *,
        grants: Iterable[str] | None = None,
        strict_readonly_check_enabled: bool | None = None,
        datasource_name: str | None = None,
    ) -> dict[str, Any]:
        limit = compiled_query.effective_limit
        if not 1 <= limit <= SYSTEM_MAX_LIMIT:
            raise ValueError("effective_limit must be between 1 and 5000")
        started = time.perf_counter()
        try:
            readonly_enabled = (
                self.strict_readonly
                if strict_readonly_check_enabled is None
                else strict_readonly_check_enabled
            )
            if readonly_enabled:
                if grants is not None:
                    strict_readonly_check(grants)
                else:
                    grant_getter = getattr(adapter, "get_grants", None)
                    if grant_getter is None:
                        raise ReadOnlyViolation(
                            "Strict read-only execution requires grants or an adapter privilege check"
                        )
                    strict_readonly_check(await grant_getter())

            backend_id = await self._backend_id(adapter, compiled_query.dialect)
            await self._configure_timeout(compiled_query.dialect, adapter)
            try:
                raw_rows = await asyncio.wait_for(
                    self._run_query(compiled_query, adapter),
                    timeout=self.query_timeout_seconds + 1.0,
                )
            except TimeoutError as exc:
                await self._cancel_best_effort(compiled_query.dialect, adapter, backend_id)
                raise QueryTimeoutError() from exc
            except asyncio.CancelledError:
                await self._cancel_best_effort(compiled_query.dialect, adapter, backend_id)
                raise
            except Exception as exc:
                if not _is_database_timeout(exc):
                    raise
                await self._cancel_best_effort(compiled_query.dialect, adapter, backend_id)
                raise QueryTimeoutError() from exc

            mask_strategies = {
                col.name: col.mask_strategy
                for col in getattr(compiled_query, "columns", ())
                if getattr(col, "mask_strategy", None) is not None
            }
            formatted = ResultFormatter(limit, self.max_payload_bytes).format(
                _rows_from_result(raw_rows),
                mask_strategies=mask_strategies or None,
            )
            execution_metadata = {
                "backend_id": backend_id,
                "effective_limit": limit,
                "requested_rows": len(formatted["rows"]),
            }
            formatted["execution_metadata"] = execution_metadata
            # Keep the short alias for existing response consumers.
            formatted["metadata"] = execution_metadata
            return formatted
        finally:
            WAREHOUSE_EXEC_DURATION_SECONDS.labels(
                datasource=datasource_name or "unknown",
                dialect=compiled_query.dialect,
            ).observe(time.perf_counter() - started)
            release = getattr(adapter, "release", None)
            if release is not None:
                await release()

    async def _run_query(self, query: CompiledQuery, adapter: AsyncSQLAdapter) -> Any:
        return await adapter.execute(query.sql, query.bind_params)

    async def _configure_timeout(self, dialect: str, adapter: AsyncSQLAdapter) -> None:
        timeout_ms = int(self.query_timeout_seconds * 1000)
        if dialect == "postgresql":
            begin_read_only = getattr(adapter, "begin_read_only", None)
            if begin_read_only is not None:
                await begin_read_only()
            else:
                begin = getattr(adapter, "begin", None)
                if begin is not None:
                    await begin(read_only=True)
            await adapter.execute(f"SET LOCAL statement_timeout = '{timeout_ms}ms'")
        elif dialect == "mysql":
            await adapter.execute(f"SET SESSION max_execution_time = {timeout_ms}")
        elif dialect == "doris":
            await adapter.execute(
                f"SET query_timeout = {max(1, int(self.query_timeout_seconds))}"
            )
        else:
            raise ValueError(f"Unsupported SQL dialect: {dialect!r}")

    async def _backend_id(self, adapter: AsyncSQLAdapter, dialect: str) -> str | None:
        connection = (
            getattr(adapter, "conn", None)
            or getattr(adapter, "connection", None)
            or getattr(adapter, "raw_connection", None)
        )
        if dialect == "postgresql" and connection is not None:
            try:
                info = getattr(connection, "info", None)
                value = getattr(info, "backend_pid", None)
            except Exception:  # noqa: BLE001 — proxy wrappers (e.g. SQLAlchemy AsyncConnection) fall back to get_backend_id()
                value = None
            if value is not None:
                return str(value)
        if dialect == "mysql" and connection is not None:
            getter = getattr(connection, "thread_id", None)
            if getter is not None:
                value = getter()
                if hasattr(value, "__await__"):
                    value = await value
                if value is not None:
                    return str(value)
        if dialect == "doris":
            result = await adapter.execute("SELECT CONNECTION_ID()")
            rows = _rows_from_result(result)
            if rows:
                value = next(iter(rows[0].values()), None)
                if value is not None:
                    return str(value)
        getter = getattr(adapter, "get_backend_id", None)
        if getter is None:
            return None
        value = await getter()
        return str(value) if value is not None else None

    async def _cancel_best_effort(
        self, dialect: str, adapter: AsyncSQLAdapter, backend_id: str | None
    ) -> None:
        try:
            await self._cancel_bounded(dialect, adapter, backend_id)
        except asyncio.CancelledError:
            _logger.warning("Backend cancellation was interrupted")
        except CancellationError:
            _logger.warning("Backend cancellation unavailable during cleanup")

    async def _cancel_bounded(
        self, dialect: str, adapter: AsyncSQLAdapter, backend_id: str | None
    ) -> None:
        if backend_id is None:
            raise CancellationError(
                f"{dialect} adapter must expose a backend ID and cancellation interface"
            )
        try:
            await asyncio.wait_for(
                self._cancel(dialect, adapter, backend_id), MAX_CLEANUP_SECONDS
            )
        except asyncio.CancelledError:
            raise CancellationError("Backend cancellation was interrupted") from None
        except Exception as exc:
            raise CancellationError(f"Backend cancellation failed: {exc}") from exc

    async def _cancel(
        self, dialect: str, adapter: AsyncSQLAdapter, backend_id: str
    ) -> None:
        cancel = getattr(adapter, "cancel", None)
        if cancel is not None:
            await cancel(backend_id)
            return
        if not backend_id.isdigit():
            raise CancellationError(f"Invalid backend ID for {dialect} cancellation")
        pid = int(backend_id)
        if dialect == "postgresql":
            await adapter.execute("SELECT pg_cancel_backend(%s)", (pid,))
            return
        if dialect in {"mysql", "doris"}:
            await adapter.execute(f"KILL QUERY {pid}")
            return
        raise ValueError(f"Unsupported SQL dialect: {dialect!r}")


__all__ = [
    "AsyncSQLAdapter",
    "CancellationError",
    "ExecutionMetadata",
    "QueryExecutor",
    "QueryTimeoutError",
    "ReadOnlyViolation",
    "strict_readonly_check",
]
