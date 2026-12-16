from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Self

import jwt
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from semantic_layer.auth.admin import (
    assert_tenant_access,
    is_platform_admin,
    require_admin_caller,
)
from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.compute import ComputeExecutor
from semantic_layer.config import Settings
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import (
    DimensionDef,
    DomainBundle,
    EntityDef,
    MeasureDef,
    MetricDef,
    PartitionConfig,
    PhysicalSource,
    RLSPolicy,
)
from semantic_layer.execution.executor import (
    AsyncSQLAdapter,
    QueryExecutor,
    QueryTimeoutError,
)
from semantic_layer.observability import AUDIT_DROPPED_TOTAL
from semantic_layer.retrieval.enum_lookup import WarehouseAdapterResolver
from semantic_layer.service import (
    AgentServiceError,
    AgentToolService,
    AuditEvent,
)
from semantic_layer.storage.audit import (
    AsyncPostgresAuditSink,
    AuditQueryFilter,
    AuditQueryPage,
    PostgresAuditQueryStore,
)
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot

_JWT_SECRET = "test-jwt-secret-key-at-least-32-bytes-long"


def _settings(**overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "meta_db_dsn": "postgresql://user:pass@localhost:5432/meta",
        "master_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "jwt_secret": _JWT_SECRET,
        "admin_roles": ("admin", "semantic_admin"),
        "platform_admin_roles": ("platform_admin",),
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _caller(
    tenant_id: str = "tenant-a",
    *,
    user_id: str = "user-1",
    roles: tuple[str, ...] = ("admin",),
    org_scopes: tuple[str, ...] = ("org-east",),
    can_view_compiled_sql: bool = True,
    trace_id: str = "tr_audit_test",
) -> CallerContext:
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        org_scopes=org_scopes,
        can_view_compiled_sql=can_view_compiled_sql,
        trace_id=trace_id,
    )


def _audit_event(
    query_id: str,
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "user-1",
    status: str = "success",
    domain_name: str = "sales",
    datasource: str = "prod_pg",
    compiled_sql: str | None = "SELECT 1",
    created_at: datetime | None = None,
) -> tuple[AuditEvent, datetime]:
    ev = AuditEvent(
        query_id=query_id,
        trace_id=f"tr_{query_id}",
        tenant_id=tenant_id,
        user_id=user_id,
        tool_name="execute_semantic_query",
        domain_name=domain_name,
        datasource=datasource,
        request_payload={"domain": domain_name, "metrics": ["valid_gmv"]},
        compiled_sql=compiled_sql,
        status=status,  # type: ignore[arg-type]
        compile_ms=12,
        exec_ms=34,
        row_count=5,
        is_truncated=False,
    )
    ts = created_at or datetime.now(UTC)
    return ev, ts


# ---------------------------------------------------------------------------
# In-memory fake MetadataDB for audit writer & query store tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeAuditRow:
    query_id: str
    trace_id: str
    tenant_id: str
    user_id: str
    tool_name: str
    domain_name: str | None
    datasource_name: str | None
    request_dsl: dict[str, Any] | None
    compiled_sql: str | None
    status: str
    error_code: str | None
    db_error_code: str | None
    compile_ms: int | None
    exec_ms: int | None
    row_count: int | None
    is_truncated: bool | None
    created_at: datetime


@dataclass
class _FakeCursor:
    db: _FakeAuditDB
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def executemany(self, query: Any, params_seq: Sequence[tuple[Any, ...]]) -> None:
        sql = " ".join(str(query).split())
        if "INSERT INTO query_audit_logs" not in sql:
            raise AssertionError(f"Unexpected executemany SQL: {sql}")
        if self.db.fail_writes_remaining > 0:
            self.db.fail_writes_remaining -= 1
            raise RuntimeError("simulated transient DB failure")
        for params in params_seq:
            (
                query_id,
                trace_id,
                tenant_id,
                user_id,
                tool_name,
                domain_name,
                datasource_name,
                request_dsl_json,
                compiled_sql,
                status,
                error_code,
                compile_ms,
                exec_ms,
                row_count,
                is_truncated,
            ) = params
            self.db.rows.append(
                _FakeAuditRow(
                    query_id=query_id,
                    trace_id=trace_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    tool_name=tool_name,
                    domain_name=domain_name,
                    datasource_name=datasource_name,
                    request_dsl=(
                        json.loads(request_dsl_json)
                        if isinstance(request_dsl_json, str)
                        else request_dsl_json
                    ),
                    compiled_sql=compiled_sql,
                    status=status,
                    error_code=error_code,
                    db_error_code=None,
                    compile_ms=compile_ms,
                    exec_ms=exec_ms,
                    row_count=row_count,
                    is_truncated=is_truncated,
                    created_at=datetime.now(UTC),
                )
            )
        self.db.batch_sizes.append(len(params_seq))

    async def execute(self, query: Any, params: tuple[Any, ...] = ()) -> None:
        sql = " ".join(str(query).split())
        self.db.executed_queries.append((sql, tuple(params)))
        matched = self.db.filter_rows(sql, params)
        if sql.startswith("SELECT COUNT(*) FROM query_audit_logs"):
            self._rows = [(len(matched),)]
            return
        if "FROM query_audit_logs" in sql:
            ordered = sorted(matched, key=lambda r: r.created_at, reverse=True)
            limit = int(params[-2])
            offset = int(params[-1])
            page = ordered[offset : offset + limit]
            self._rows = [
                (
                    r.query_id,
                    r.trace_id,
                    r.tenant_id,
                    r.user_id,
                    r.tool_name,
                    r.domain_name,
                    r.datasource_name,
                    r.request_dsl,
                    r.compiled_sql,
                    r.status,
                    r.error_code,
                    r.db_error_code,
                    r.compile_ms,
                    r.exec_ms,
                    r.row_count,
                    r.is_truncated,
                    r.created_at,
                )
                for r in page
            ]
            return
        raise AssertionError(f"Unexpected execute SQL: {sql}")

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class _FakeConnection:
    db: _FakeAuditDB

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(db=self.db)

    @asynccontextmanager
    async def transaction(self):
        yield self


@dataclass
class _FakePool:
    db: _FakeAuditDB

    @asynccontextmanager
    async def connection(self):
        yield _FakeConnection(db=self.db)


@dataclass
class _FakeAuditDB:
    rows: list[_FakeAuditRow] = field(default_factory=list)
    batch_sizes: list[int] = field(default_factory=list)
    fail_writes_remaining: int = 0
    executed_queries: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    @property
    def pool(self) -> _FakePool:
        return _FakePool(db=self)

    def filter_rows(self, sql: str, params: tuple[Any, ...]) -> list[_FakeAuditRow]:
        where_part = ""
        if "WHERE " in sql:
            where_part = sql.split("WHERE ", 1)[1]
            for tail in (" ORDER BY ", " LIMIT "):
                if tail in where_part:
                    where_part = where_part.split(tail, 1)[0]
        conditions = [c.strip() for c in where_part.split(" AND ") if c.strip()] if where_part else []
        filter_params = params[: len(conditions)]
        result = list(self.rows)
        for cond, val in zip(conditions, filter_params, strict=True):
            if cond == "tenant_id = %s":
                result = [r for r in result if r.tenant_id == val]
            elif cond == "user_id = %s":
                result = [r for r in result if r.user_id == val]
            elif cond == "status = %s":
                result = [r for r in result if r.status == val]
            elif cond == "query_id = %s":
                result = [r for r in result if r.query_id == val]
            elif cond == "domain_name = %s":
                result = [r for r in result if r.domain_name == val]
            elif cond == "created_at >= %s":
                result = [r for r in result if r.created_at >= val]
            elif cond == "created_at <= %s":
                result = [r for r in result if r.created_at <= val]
            else:
                raise AssertionError(f"Unhandled WHERE condition in fake DB: {cond}")
        return result


# ---------------------------------------------------------------------------
# 1. AsyncPostgresAuditSink tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_sink_drops_overflow_non_blockingly_and_increments_metric() -> None:
    db = _FakeAuditDB()
    dropped: list[tuple[str, str]] = []
    sink = AsyncPostgresAuditSink(
        db,  # type: ignore[arg-type]
        queue_maxsize=2,
        batch_size=10,
        flush_interval_sec=5.0,
        on_drop=lambda reason, ev: dropped.append((reason, ev.query_id)),
    )
    before = AUDIT_DROPPED_TOTAL.labels(reason="queue_full")._value.get()

    ev1, _ = _audit_event("qry_1")
    ev2, _ = _audit_event("qry_2")
    ev3, _ = _audit_event("qry_3")
    await sink.record(ev1)
    await sink.record(ev2)
    await sink.record(ev3)

    after = AUDIT_DROPPED_TOTAL.labels(reason="queue_full")._value.get()
    assert after - before == 1.0
    assert dropped == [("queue_full", "qry_3")]

    await sink.stop(timeout=2.0)
    assert [r.query_id for r in db.rows] == ["qry_1", "qry_2"]


@pytest.mark.asyncio
async def test_audit_sink_flushes_on_batch_threshold_and_interval_and_drains_on_stop() -> None:
    db = _FakeAuditDB()
    sink = AsyncPostgresAuditSink(
        db,  # type: ignore[arg-type]
        queue_maxsize=100,
        batch_size=3,
        flush_interval_sec=10.0,
    )
    await sink.start()
    await sink.start()  # idempotent

    # Reaching batch_size=3 wakes the worker immediately without waiting 10s
    for idx in range(3):
        ev, _ = _audit_event(f"qry_batch_{idx}", compiled_sql=f"SELECT {idx}")
        await sink.record(ev)

    for _ in range(50):
        if len(db.rows) >= 3:
            break
        await asyncio.sleep(0.01)

    assert len(db.rows) == 3
    assert db.batch_sizes == [3]
    assert db.rows[0].compiled_sql == "SELECT 0"
    assert db.rows[0].datasource_name == "prod_pg"

    # Remaining item (< batch_size) is flushed cleanly on stop()
    ev_last, _ = _audit_event("qry_tail", compiled_sql="SELECT 99")
    await sink.record(ev_last)
    await sink.stop(timeout=2.0)

    assert len(db.rows) == 4
    assert db.rows[-1].query_id == "qry_tail"
    assert db.rows[-1].compiled_sql == "SELECT 99"

    # Post-stop record drops with reason="shutdown"
    shutdown_before = AUDIT_DROPPED_TOTAL.labels(reason="shutdown")._value.get()
    ev_after, _ = _audit_event("qry_after_stop")
    await sink.record(ev_after)
    assert AUDIT_DROPPED_TOTAL.labels(reason="shutdown")._value.get() - shutdown_before == 1.0


@pytest.mark.asyncio
async def test_audit_sink_survives_transient_db_error_and_flushes_on_interval() -> None:
    db = _FakeAuditDB(fail_writes_remaining=1)
    sink = AsyncPostgresAuditSink(
        db,  # type: ignore[arg-type]
        queue_maxsize=20,
        batch_size=10,
        flush_interval_sec=0.03,
    )
    await sink.start()

    ev1, _ = _audit_event("qry_fail_first")
    await sink.record(ev1)
    await asyncio.sleep(0.08)

    ev2, _ = _audit_event("qry_recover")
    await sink.record(ev2)
    for _ in range(50):
        if len(db.rows) >= 1:
            break
        await asyncio.sleep(0.01)

    await sink.stop(timeout=2.0)
    assert [r.query_id for r in db.rows] == ["qry_recover"]


# ---------------------------------------------------------------------------
# 2. AuditEvent.compiled_sql propagation in AgentToolService
# ---------------------------------------------------------------------------


@dataclass
class _FakeDomainStore:
    snapshots_map: dict[str, DomainSnapshot]

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return list(self.snapshots_map.values())

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.snapshots_map.get(domain)

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {k: v.version_id for k, v in self.snapshots_map.items()}


class _FakeAdapter:
    def __init__(self, *, rows: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self._rows = rows or []
        self._error = error

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if sql.startswith(("SET ", "SELECT CONNECTION_ID")):
            return []
        if self._error is not None:
            raise self._error
        return self._rows


class _FakeResolver(WarehouseAdapterResolver):
    def __init__(self, adapter: AsyncSQLAdapter) -> None:
        self._adapter = adapter

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]:
        return self._adapter, "postgresql", ("SELECT",)


class _CapturingAuditSink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)


async def _build_agent_service(adapter: AsyncSQLAdapter, sink: _CapturingAuditSink) -> AgentToolService:
    bundle = DomainBundle(
        version="1.0.0",
        domain="sales",
        display_name="Sales",
        datasource="prod_pg",
        timezone="UTC",
        entities=[
            EntityDef(
                name="sales_order",
                display_name="Sales Order",
                physical_source=PhysicalSource(
                    table="dwd.sales_order",
                    partition=PartitionConfig(
                        column="dt",
                        dimension="order_date",
                        physical_format="date",
                        require_filter=True,
                        max_range_days=90,
                    ),
                ),
                primary_key="id",
                default_time_dimension="order_date",
                rls_policies=[
                    RLSPolicy(
                        name="tenant_scope",
                        column="tenant_id",
                        context_key="tenant_id",
                        operator="eq",
                    )
                ],
                measures=[MeasureDef(name="total_amount", column="total_amount", type="decimal")],
                dimensions=[DimensionDef(name="order_date", column="order_date", type="date")],
            )
        ],
        metrics=[
            MetricDef(
                name="valid_gmv",
                display_name="Valid GMV",
                type="atomic",
                entity="sales_order",
                expression="SUM(total_amount)",
            )
        ],
    )
    ir = build_domain_ir(bundle)
    snap = DomainSnapshot(
        domain="sales",
        version_id="00000000-0000-0000-0000-000000000001",
        compiled_ir=ir.to_dict(),
    )
    cache = DomainIRCache(store=_FakeDomainStore({"sales": snap}), listen_dsn=None)
    await cache.warm_up()
    return AgentToolService(
        ir_cache=cache,
        compiler_pipeline=CompilerPipeline(),
        query_executor=QueryExecutor(query_timeout_seconds=5.0),
        compute_executor=ComputeExecutor(max_workers=2),
        adapter_resolver=_FakeResolver(adapter),
        audit_sink=sink,
    )


@pytest.mark.asyncio
async def test_execute_semantic_query_populates_audit_compiled_sql_on_success_and_post_compile_error() -> None:
    dsl = {
        "domain": "sales",
        "metrics": ["valid_gmv"],
        "time_dimension": {
            "name": "sales_order.order_date",
            "granularity": "none",
            "date_range": ["2026-01-01", "2026-01-05"],
        },
    }
    caller = _caller(roles=("analyst",), can_view_compiled_sql=False)

    # Success case: AuditEvent records compiled_sql even when caller cannot view compiled SQL
    ok_sink = _CapturingAuditSink()
    ok_svc = await _build_agent_service(_FakeAdapter(rows=[{"valid_gmv": 100}]), ok_sink)
    resp = await ok_svc.execute_semantic_query(dsl, caller)
    assert resp.lineage_summary.compiled_sql is None
    assert len(ok_sink.events) == 1
    assert ok_sink.events[0].status == "success"
    assert ok_sink.events[0].compiled_sql is not None
    assert "SELECT" in ok_sink.events[0].compiled_sql
    assert ok_sink.events[0].datasource == "prod_pg"

    # Post-compile timeout case: AuditEvent still captures compiled_sql
    timeout_sink = _CapturingAuditSink()
    timeout_svc = await _build_agent_service(
        _FakeAdapter(error=QueryTimeoutError("statement timeout")),
        timeout_sink,
    )
    with pytest.raises(AgentServiceError) as exc_info:
        await timeout_svc.execute_semantic_query(dsl, caller)
    assert exc_info.value.error_code == "QUERY_TIMEOUT"
    assert len(timeout_sink.events) == 1
    assert timeout_sink.events[0].status == "timeout"
    assert timeout_sink.events[0].compiled_sql is not None
    assert "SELECT" in timeout_sink.events[0].compiled_sql


# ---------------------------------------------------------------------------
# 3. PostgresAuditQueryStore tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_query_store_tenant_isolation_filtering_pagination_and_sql_masking() -> None:
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    db = _FakeAuditDB(
        rows=[
            _FakeAuditRow(
                query_id="qry_a1",
                trace_id="tr_a1",
                tenant_id="tenant-a",
                user_id="alice",
                tool_name="execute_semantic_query",
                domain_name="sales",
                datasource_name="pg_a",
                request_dsl={"domain": "sales"},
                compiled_sql="SELECT 1 AS a1",
                status="success",
                error_code=None,
                db_error_code=None,
                compile_ms=10,
                exec_ms=20,
                row_count=1,
                is_truncated=False,
                created_at=t0,
            ),
            _FakeAuditRow(
                query_id="qry_a2",
                trace_id="tr_a2",
                tenant_id="tenant-a",
                user_id="bob",
                tool_name="execute_semantic_query",
                domain_name="sales",
                datasource_name="pg_a",
                request_dsl={"domain": "sales"},
                compiled_sql="SELECT 2 AS a2",
                status="timeout",
                error_code="QUERY_TIMEOUT",
                db_error_code=None,
                compile_ms=15,
                exec_ms=5000,
                row_count=None,
                is_truncated=None,
                created_at=t0 + timedelta(minutes=10),
            ),
            _FakeAuditRow(
                query_id="qry_a3",
                trace_id="tr_a3",
                tenant_id="tenant-a",
                user_id="alice",
                tool_name="execute_semantic_query",
                domain_name="finance",
                datasource_name="pg_a",
                request_dsl={"domain": "finance"},
                compiled_sql="SELECT 3 AS a3",
                status="success",
                error_code=None,
                db_error_code=None,
                compile_ms=11,
                exec_ms=22,
                row_count=2,
                is_truncated=False,
                created_at=t0 + timedelta(minutes=20),
            ),
            _FakeAuditRow(
                query_id="qry_b1",
                trace_id="tr_b1",
                tenant_id="tenant-b",
                user_id="carol",
                tool_name="execute_semantic_query",
                domain_name="sales",
                datasource_name="pg_b",
                request_dsl={"domain": "sales"},
                compiled_sql="SELECT 4 AS b1",
                status="success",
                error_code=None,
                db_error_code=None,
                compile_ms=8,
                exec_ms=19,
                row_count=3,
                is_truncated=False,
                created_at=t0 + timedelta(minutes=30),
            ),
        ]
    )
    store = PostgresAuditQueryStore(db)  # type: ignore[arg-type]

    # Tenant admin cannot escape tenant_id even if flt.tenant_id="tenant-b"
    tenant_caller = _caller(tenant_id="tenant-a", roles=("admin",), can_view_compiled_sql=False)
    page1 = await store.query_logs(
        AuditQueryFilter(tenant_id="tenant-b", limit=2, offset=0),
        caller=tenant_caller,
        is_platform_admin=False,
    )
    assert isinstance(page1, AuditQueryPage)
    assert page1.total == 3
    assert page1.limit == 2
    assert page1.offset == 0
    assert [item.query_id for item in page1.items] == ["qry_a3", "qry_a2"]
    # compiled_sql masked when can_view_compiled_sql=False
    assert all(item.compiled_sql is None for item in page1.items)

    # Filter by user_id, status, domain_name, start_time, end_time + pagination offset
    filtered_page = await store.query_logs(
        AuditQueryFilter(
            user_id="alice",
            status="success",
            domain_name="finance",
            start_time=t0 + timedelta(minutes=5),
            end_time=t0 + timedelta(minutes=25),
            limit=10,
            offset=0,
        ),
        caller=_caller(tenant_id="tenant-a", roles=("admin",), can_view_compiled_sql=True),
        is_platform_admin=False,
    )
    assert filtered_page.total == 1
    assert len(filtered_page.items) == 1
    assert filtered_page.items[0].query_id == "qry_a3"
    assert filtered_page.items[0].compiled_sql == "SELECT 3 AS a3"

    # Platform admin sees all tenants when flt.tenant_id is None, or filters when provided
    platform_caller = _caller(
        tenant_id="tenant-ops",
        roles=("platform_admin",),
        can_view_compiled_sql=True,
    )
    all_page = await store.query_logs(
        AuditQueryFilter(limit=10, offset=0),
        caller=platform_caller,
        is_platform_admin=True,
    )
    assert all_page.total == 4
    assert [item.query_id for item in all_page.items] == ["qry_b1", "qry_a3", "qry_a2", "qry_a1"]

    b_only_page = await store.query_logs(
        AuditQueryFilter(tenant_id="tenant-b", query_id="qry_b1"),
        caller=platform_caller,
        is_platform_admin=True,
    )
    assert b_only_page.total == 1
    assert b_only_page.items[0].tenant_id == "tenant-b"


# ---------------------------------------------------------------------------
# 4. Admin RBAC & assert_tenant_access tests
# ---------------------------------------------------------------------------


def _make_jwt(tenant_id: str, roles: list[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": "u_admin_1",
            "tenant_id": tenant_id,
            "roles": roles,
            "exp": now + 300,
        },
        _JWT_SECRET,
        algorithm="HS256",
    )


def test_require_admin_caller_rbac_via_fastapi_dependency() -> None:
    cfg = _settings()
    app = FastAPI()
    app.state.settings = cfg

    @app.get("/admin-check")
    async def _admin_check(
        caller: Annotated[CallerContext, Depends(require_admin_caller)],
    ) -> dict[str, Any]:
        return {"tenant_id": caller.tenant_id, "roles": list(caller.roles)}

    client = TestClient(app)

    # Unauthenticated -> 401
    resp_unauth = client.get("/admin-check")
    assert resp_unauth.status_code == 401

    # Authenticated non-admin -> 403 ADMIN_FORBIDDEN
    analyst_token = _make_jwt("tenant-a", ["analyst"])
    resp_forbidden = client.get(
        "/admin-check", headers={"Authorization": f"Bearer {analyst_token}"}
    )
    assert resp_forbidden.status_code == 403
    assert resp_forbidden.json()["detail"]["error_code"] == "ADMIN_FORBIDDEN"

    # Tenant admin -> 200
    admin_token = _make_jwt("tenant-a", ["semantic_admin"])
    resp_admin = client.get(
        "/admin-check", headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert resp_admin.status_code == 200
    assert resp_admin.json() == {"tenant_id": "tenant-a", "roles": ["semantic_admin"]}

    # Platform admin -> 200
    platform_token = _make_jwt("tenant-ops", ["platform_admin"])
    resp_platform = client.get(
        "/admin-check", headers={"Authorization": f"Bearer {platform_token}"}
    )
    assert resp_platform.status_code == 200
    assert resp_platform.json() == {"tenant_id": "tenant-ops", "roles": ["platform_admin"]}


def test_is_platform_admin_and_assert_tenant_access() -> None:
    cfg = _settings()
    tenant_admin = _caller(tenant_id="tenant-a", roles=("admin",))
    platform_admin = _caller(tenant_id="tenant-ops", roles=("platform_admin",))

    assert is_platform_admin(tenant_admin, cfg) is False
    assert is_platform_admin(platform_admin, cfg) is True

    # Platform admin passes across tenants and global (None) resources
    assert_tenant_access(platform_admin, "tenant-a", settings=cfg)
    assert_tenant_access(platform_admin, "tenant-b", settings=cfg)
    assert_tenant_access(platform_admin, None, settings=cfg)

    # Tenant admin passes on own tenant
    assert_tenant_access(tenant_admin, "tenant-a", settings=cfg)

    # Tenant admin passes on global domain (resource_tenant_id=None) ONLY when allowed_tenants includes caller
    assert_tenant_access(
        tenant_admin,
        None,
        settings=cfg,
        allowed_tenants=("tenant-a", "tenant-b"),
    )

    # Tenant admin blocked on another tenant -> 403 TENANT_FORBIDDEN
    with pytest.raises(HTTPException) as exc_cross:
        assert_tenant_access(tenant_admin, "tenant-b", settings=cfg)
    assert exc_cross.value.status_code == 403
    assert exc_cross.value.detail["error_code"] == "TENANT_FORBIDDEN"

    # Tenant admin blocked on global resource (None) without matching allowed_tenants
    with pytest.raises(HTTPException) as exc_global:
        assert_tenant_access(tenant_admin, None, settings=cfg)
    assert exc_global.value.status_code == 403
    assert exc_global.value.detail["error_code"] == "TENANT_FORBIDDEN"

    with pytest.raises(HTTPException) as exc_unlisted:
        assert_tenant_access(
            tenant_admin,
            None,
            settings=cfg,
            allowed_tenants=("tenant-b",),
        )
    assert exc_unlisted.value.status_code == 403
    assert exc_unlisted.value.detail["error_code"] == "TENANT_FORBIDDEN"
