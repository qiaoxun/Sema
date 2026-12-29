from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.auth.context import CallerContext
from semantic_layer.observability import AUDIT_DROPPED_TOTAL
from semantic_layer.service.agent_service import AuditEvent, AuditStatus
from semantic_layer.storage.db import MetadataDB

logger = structlog.get_logger(__name__)

_INSERT_AUDIT_SQL = """
INSERT INTO query_audit_logs (
    query_id, trace_id, tenant_id, user_id, tool_name,
    domain_name, datasource_name, request_dsl, request_fingerprint, compiled_sql,
    lineage_json, status, error_code, compile_ms, exec_ms, row_count, is_truncated
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s)
ON CONFLICT (query_id, created_at) DO NOTHING
"""


class AsyncPostgresAuditSink:
    """Non-blocking bounded-queue AuditSink flushing batches to PostgreSQL."""

    def __init__(
        self,
        meta_db: MetadataDB,
        *,
        queue_maxsize: int = 10_000,
        batch_size: int = 500,
        flush_interval_sec: float = 2.0,
        on_drop: Callable[[str, AuditEvent], None] | None = None,
    ) -> None:
        self._db = meta_db
        self._queue: asyncio.Queue[AuditEvent] = asyncio.Queue(maxsize=queue_maxsize)
        self._batch_size = max(1, batch_size)
        self._flush_interval_sec = max(0.01, flush_interval_sec)
        self._on_drop = on_drop
        self._wake_event = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the background async batch flusher loop (idempotent)."""
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="audit-sink-flusher")

    async def record(self, event: AuditEvent) -> None:
        """Enqueue an audit event without blocking; drop immediately on full/shutdown."""
        if self._stopping:
            self._handle_drop("shutdown", event)
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._handle_drop("queue_full", event)
            return
        if self._queue.qsize() >= self._batch_size:
            self._wake_event.set()

    async def stop(self, timeout: float = 5.0) -> None:
        """Signal shutdown and drain remaining queued audit events up to timeout."""
        self._stopping = True
        self._wake_event.set()
        task = self._task
        self._task = None
        if task is None:
            if not self._queue.empty():
                try:
                    await asyncio.wait_for(self._flush_available(), timeout=timeout)
                except TimeoutError:
                    remaining = self._queue.qsize()
                    if remaining:
                        AUDIT_DROPPED_TOTAL.labels(reason="shutdown").inc(remaining)
                    logger.warning("audit_stop_flush_timeout", remaining=remaining)
            return
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except TimeoutError:
            remaining = self._queue.qsize()
            if remaining:
                AUDIT_DROPPED_TOTAL.labels(reason="shutdown").inc(remaining)
            logger.warning("audit_stop_drain_timeout", remaining=remaining)
        except asyncio.CancelledError:
            pass

    def _handle_drop(self, reason: str, event: AuditEvent) -> None:
        AUDIT_DROPPED_TOTAL.labels(reason=reason).inc()
        logger.warning(
            "audit_event_dropped",
            reason=reason,
            query_id=event.query_id,
            tenant_id=event.tenant_id,
            tool_name=event.tool_name,
        )
        if self._on_drop is not None:
            self._on_drop(reason, event)

    async def _run_loop(self) -> None:
        while True:
            if not self._stopping:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=self._flush_interval_sec,
                    )
                self._wake_event.clear()
            await self._flush_available()
            if self._stopping:
                break

    async def _flush_available(self) -> None:
        while not self._queue.empty():
            batch: list[AuditEvent] = []
            while len(batch) < self._batch_size:
                try:
                    batch.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            if not batch:
                break
            try:
                await self._write_batch(batch)
            except Exception:
                logger.exception("audit_batch_write_failed", batch_size=len(batch))
                break

    async def _write_batch(self, batch: list[AuditEvent]) -> None:
        params = [
            (
                ev.query_id,
                ev.trace_id,
                ev.tenant_id,
                ev.user_id,
                ev.tool_name,
                ev.domain_name,
                ev.datasource,
                json.dumps(ev.request_payload, separators=(",", ":"), default=str),
                ev.request_fingerprint,
                ev.compiled_sql,
                json.dumps(ev.lineage_metadata, separators=(",", ":"), default=str)
                if ev.lineage_metadata
                else None,
                ev.status,
                ev.error_code,
                ev.compile_ms,
                ev.exec_ms,
                ev.row_count,
                ev.is_truncated,
            )
            for ev in batch
        ]
        async with (
            self._db.pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.executemany(_INSERT_AUDIT_SQL, params)


class AuditQueryFilter(BaseModel):
    """Filter and pagination parameters for querying audit logs."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str | None = None
    user_id: str | None = None
    status: AuditStatus | None = None
    query_id: str | None = None
    domain_name: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


class AuditLogEntry(BaseModel):
    """Single audit log record returned by PostgresAuditQueryStore."""

    model_config = ConfigDict(frozen=True)

    query_id: str
    trace_id: str
    tenant_id: str
    user_id: str
    tool_name: str
    domain_name: str | None = None
    datasource_name: str | None = None
    request_dsl: dict[str, Any] | None = None
    request_fingerprint: str | None = None
    compiled_sql: str | None = None
    lineage_json: dict[str, Any] | None = None
    status: str
    error_code: str | None = None
    db_error_code: str | None = None
    compile_ms: int | None = None
    exec_ms: int | None = None
    row_count: int | None = None
    is_truncated: bool | None = None
    created_at: datetime


class AuditQueryPage(BaseModel):
    """Paginated audit log response."""

    model_config = ConfigDict(frozen=True)

    items: list[AuditLogEntry]
    total: int
    limit: int
    offset: int


class PostgresAuditQueryStore:
    """Tenant-isolated paginated query store over query_audit_logs."""

    def __init__(self, meta_db: MetadataDB) -> None:
        self._db = meta_db

    async def query_logs(
        self,
        flt: AuditQueryFilter,
        *,
        caller: CallerContext,
        is_platform_admin: bool,
    ) -> AuditQueryPage:
        """Query audit logs with strict tenant isolation and SQL masking."""
        clauses: list[str] = []
        params: list[Any] = []

        if not is_platform_admin:
            clauses.append("tenant_id = %s")
            params.append(caller.tenant_id)
        elif flt.tenant_id is not None:
            clauses.append("tenant_id = %s")
            params.append(flt.tenant_id)

        optional_filters: tuple[tuple[str, Any], ...] = (
            ("user_id = %s", flt.user_id),
            ("status = %s", flt.status),
            ("query_id = %s", flt.query_id),
            ("domain_name = %s", flt.domain_name),
            ("created_at >= %s", flt.start_time),
            ("created_at <= %s", flt.end_time),
        )
        for clause, value in optional_filters:
            if value is not None:
                clauses.append(clause)
                params.append(value)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        count_sql = f"SELECT COUNT(*) FROM query_audit_logs {where_sql}"
        select_sql = (
            "SELECT query_id, trace_id, tenant_id, user_id, tool_name, "
            "domain_name, datasource_name, request_dsl, request_fingerprint, compiled_sql, "
            "lineage_json, status, error_code, db_error_code, compile_ms, exec_ms, "
            "row_count, is_truncated, created_at "
            f"FROM query_audit_logs {where_sql} "
            "ORDER BY created_at DESC LIMIT %s OFFSET %s"
        )

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(count_sql, tuple(params))
            count_row = await cur.fetchone()
            total = int(count_row[0]) if count_row is not None else 0

            await cur.execute(select_sql, (*params, flt.limit, flt.offset))
            rows = await cur.fetchall()

        items = [
            _row_to_entry(row, can_view_compiled_sql=caller.can_view_compiled_sql)
            for row in rows
        ]
        return AuditQueryPage(
            items=items,
            total=total,
            limit=flt.limit,
            offset=flt.offset,
        )


    async def get_by_query_id(
        self,
        query_id: str,
        *,
        caller: CallerContext,
        is_platform_admin: bool = False,
        include_compiled_sql: bool = True,
    ) -> AuditLogEntry | None:
        """Fetch the latest audit record for ``query_id`` scoped strictly to the caller."""
        clauses = ["query_id = %s"]
        params: list[Any] = [query_id]
        if not is_platform_admin:
            clauses.append("tenant_id = %s")
            params.append(caller.tenant_id)
        where_sql = f"WHERE {' AND '.join(clauses)}"
        select_sql = (
            "SELECT query_id, trace_id, tenant_id, user_id, tool_name, "
            "domain_name, datasource_name, request_dsl, request_fingerprint, compiled_sql, "
            "lineage_json, status, error_code, db_error_code, compile_ms, exec_ms, "
            "row_count, is_truncated, created_at "
            f"FROM query_audit_logs {where_sql} "
            "ORDER BY created_at DESC LIMIT 1"
        )
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(select_sql, tuple(params))
            row = await cur.fetchone()
        if row is None:
            return None
        return _row_to_entry(
            row,
            can_view_compiled_sql=include_compiled_sql and caller.can_view_compiled_sql,
        )

    async def query_exploratory_candidates(
        self,
        *,
        caller: CallerContext,
        is_platform_admin: bool = False,
        tenant_id: str | None = None,
        domain_name: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        min_count: int = 1,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Cluster repeated successful exploratory queries by semantic request fingerprint."""
        clauses = [
            "tool_name = 'execute_exploratory_query'",
            "status = 'success'",
            "request_fingerprint IS NOT NULL",
        ]
        params: list[Any] = []
        if not is_platform_admin:
            clauses.append("tenant_id = %s")
            params.append(caller.tenant_id)
        elif tenant_id is not None:
            clauses.append("tenant_id = %s")
            params.append(tenant_id)
        if domain_name is not None:
            clauses.append("domain_name = %s")
            params.append(domain_name)
        if start_time is not None:
            clauses.append("created_at >= %s")
            params.append(start_time)
        if end_time is not None:
            clauses.append("created_at <= %s")
            params.append(end_time)

        where_sql = f"WHERE {' AND '.join(clauses)}"
        sql = f"""
            SELECT
                tenant_id,
                domain_name,
                datasource_name,
                request_fingerprint,
                COUNT(*)::integer AS occurrence_count,
                COUNT(DISTINCT user_id)::integer AS distinct_users,
                AVG(exec_ms)::double precision AS avg_exec_ms,
                MAX(exec_ms)::integer AS max_exec_ms,
                MAX(created_at) AS last_seen_at,
                (ARRAY_AGG(request_dsl ORDER BY created_at DESC))[1] AS sample_dsl,
                (ARRAY_AGG(query_id ORDER BY created_at DESC))[1] AS latest_query_id
            FROM query_audit_logs
            {where_sql}
            GROUP BY tenant_id, domain_name, datasource_name, request_fingerprint
            HAVING COUNT(*) >= %s
            ORDER BY occurrence_count DESC, last_seen_at DESC
            LIMIT %s
        """
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, (*params, max(1, min_count), max(1, min(limit, 200))))
            rows = await cur.fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            raw_dsl = row[9]
            if isinstance(raw_dsl, str):
                sample_dsl = json.loads(raw_dsl)
            elif raw_dsl is None:
                sample_dsl = None
            else:
                sample_dsl = dict(raw_dsl)
            results.append(
                {
                    "tenant_id": str(row[0]),
                    "domain_name": row[1],
                    "datasource_name": row[2],
                    "request_fingerprint": str(row[3]),
                    "occurrence_count": int(row[4]),
                    "distinct_users": int(row[5]),
                    "avg_exec_ms": round(float(row[6]), 2) if row[6] is not None else None,
                    "max_exec_ms": int(row[7]) if row[7] is not None else None,
                    "last_seen_at": row[8],
                    "sample_dsl": sample_dsl,
                    "latest_query_id": str(row[10]),
                }
            )
        return results


def _row_to_entry(row: tuple[Any, ...], *, can_view_compiled_sql: bool) -> AuditLogEntry:
    (
        query_id,
        trace_id,
        tenant_id,
        user_id,
        tool_name,
        domain_name,
        datasource_name,
        raw_request_dsl,
        request_fingerprint,
        raw_compiled_sql,
        raw_lineage_json,
        status_val,
        error_code,
        db_error_code,
        compile_ms,
        exec_ms,
        row_count,
        is_truncated,
        created_at,
    ) = row
    request_dsl: dict[str, Any] | None
    if isinstance(raw_request_dsl, str):
        request_dsl = json.loads(raw_request_dsl)
    elif raw_request_dsl is None:
        request_dsl = None
    else:
        request_dsl = dict(raw_request_dsl)

    lineage_json: dict[str, Any] | None
    if isinstance(raw_lineage_json, str):
        lineage_json = json.loads(raw_lineage_json)
    elif raw_lineage_json is None:
        lineage_json = None
    else:
        lineage_json = dict(raw_lineage_json)

    return AuditLogEntry(
        query_id=str(query_id),
        trace_id=str(trace_id),
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        tool_name=str(tool_name),
        domain_name=domain_name,
        datasource_name=datasource_name,
        request_dsl=request_dsl,
        request_fingerprint=request_fingerprint,
        compiled_sql=raw_compiled_sql if can_view_compiled_sql else None,
        lineage_json=lineage_json,
        status=str(status_val),
        error_code=error_code,
        db_error_code=db_error_code,
        compile_ms=int(compile_ms) if compile_ms is not None else None,
        exec_ms=int(exec_ms) if exec_ms is not None else None,
        row_count=int(row_count) if row_count is not None else None,
        is_truncated=bool(is_truncated) if is_truncated is not None else None,
        created_at=created_at,
    )


__all__ = [
    "AsyncPostgresAuditSink",
    "AuditLogEntry",
    "AuditQueryFilter",
    "AuditQueryPage",
    "PostgresAuditQueryStore",
]
