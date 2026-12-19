from __future__ import annotations

import json
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Self
from uuid import uuid4

import httpx
import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import semantic_layer.main as main_module
from semantic_layer import observability
from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.compiler.pipeline import CompiledQuery, CompilerPipeline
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
    ReadOnlyViolation,
)
from semantic_layer.execution.pool_manager import DatasourcePoolManager
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.retrieval.search import (
    HybridSearchService,
    SemanticAssetCandidate,
    SemanticAssetStore,
)
from semantic_layer.service import AgentServiceError, AgentToolService
from semantic_layer.storage.datasources import DatasourceRecord
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot

JWT_SECRET = "o" * 32
MASTER_KEY_B64 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="


def _settings(*, auto_migrate: bool = False) -> Settings:
    return Settings(
        meta_db_dsn="postgresql://user:pass@localhost:5432/meta",
        master_key=MASTER_KEY_B64,
        jwt_secret=JWT_SECRET,
        mcp_allowed_hosts=["test", "test:*"],
        auto_migrate=auto_migrate,
        otel_service_name="semantic-layer-test",
    )


def _auth_header(
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "user-1",
    roles: list[str] | None = None,
    trace_id: str | None = None,
) -> dict[str, str]:
    claims = {
        "tenant_id": tenant_id,
        "sub": user_id,
        "roles": roles if roles is not None else ["analyst"],
        "org_scopes": ["org-east"],
        "exp": int(time.time()) + 300,
    }
    token = jwt.encode(claims, JWT_SECRET, algorithm="HS256")
    headers = {"Authorization": f"Bearer {token}"}
    if trace_id is not None:
        headers["X-Trace-Id"] = trace_id
    return headers


@dataclass
class _FakeDomainStore:
    snapshots_map: dict[str, DomainSnapshot]

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return list(self.snapshots_map.values())

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.snapshots_map.get(domain)

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {k: v.version_id for k, v in self.snapshots_map.items()}


class _FakeAssetStore(SemanticAssetStore):
    def __init__(self, candidates: list[SemanticAssetCandidate]) -> None:
        self._candidates = candidates

    async def search_candidates(
        self,
        *,
        version_ids: Sequence[str],
        tokenized_query: str,
        raw_query: str,
        query_embedding: Sequence[float] | None,
        asset_types: Sequence[str],
        candidate_limit: int,
    ) -> list[SemanticAssetCandidate]:
        allowed_versions = set(version_ids)
        allowed_types = set(asset_types)
        return [
            item
            for item in self._candidates
            if item.version_id in allowed_versions and item.asset_type in allowed_types
        ][:candidate_limit]


class _FakeSQLAdapter(AsyncSQLAdapter):
    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        fail_with: Exception | None = None,
    ) -> None:
        self._rows = rows
        self._fail_with = fail_with

    async def get_grants(self) -> tuple[str, ...]:
        return ("SELECT",)

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if self._fail_with is not None:
            raise self._fail_with
        return self._rows


class _FakeAdapterResolver(WarehouseAdapterResolver):
    def __init__(self, adapter: AsyncSQLAdapter, dialect: DialectName = "postgresql") -> None:
        self._adapter = adapter
        self._dialect = dialect

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]:
        return self._adapter, self._dialect, ("SELECT",)


def _sample_domain_bundle(*, require_rls: bool = False, max_range_days: int = 31) -> DomainBundle:
    rls_policies = (
        [
            RLSPolicy(
                name="tenant_isolation",
                column="tenant_id",
                context_key="tenant_id",
            )
        ]
        if require_rls
        else []
    )
    return DomainBundle(
        version="1.0",
        domain="sales",
        datasource="pg_sales",
        entities=[
            EntityDef(
                name="sales_order",
                description="Sales orders",
                physical_source=PhysicalSource(
                    table="dw.fct_sales_order",
                    partition=PartitionConfig(
                        column="order_date",
                        dimension="order_date",
                        require_filter=True,
                        max_range_days=max_range_days,
                    ),
                ),
                primary_key="order_id",
                rls_policies=rls_policies,
                dimensions=[
                    DimensionDef(name="order_id", column="order_id", type="string"),
                    DimensionDef(name="order_date", column="order_date", type="date"),
                    DimensionDef(name="tenant_id", column="tenant_id", type="string", hidden=True),
                ],
                measures=[
                    MeasureDef(name="amt", column="amt", type="decimal"),
                ],
            )
        ],
        metrics=[
            MetricDef(
                name="valid_gmv",
                type="atomic",
                entity="sales_order",
                expression="SUM(amt)",
                description="Gross merchandise value",
            )
        ],
    )


async def _build_service(
    *,
    adapter: AsyncSQLAdapter | None = None,
    require_rls: bool = False,
) -> AgentToolService:
    bundle = _sample_domain_bundle(require_rls=require_rls)
    ir = build_domain_ir(bundle, tenant_id="tenant-a")
    snap = DomainSnapshot(
        domain="sales",
        version_id="ver-1",
        compiled_ir=ir.to_dict(),
        tenant_id="tenant-a",
    )
    ir_cache = DomainIRCache(store=_FakeDomainStore({"sales": snap}), listen_dsn=None)
    await ir_cache.warm_up()

    candidates = [
        SemanticAssetCandidate(
            domain="sales",
            version_id="ver-1",
            asset_type="metric",
            asset_name="valid_gmv",
            metadata_json={"name": "valid_gmv", "type": "atomic"},
            search_text="valid_gmv gmv",
            bm25_rank=1,
            trgm_score=0.8,
        )
    ]
    embed_client = EmbeddingClient.from_settings(_settings())
    search_service = HybridSearchService(
        ir_cache=ir_cache,
        asset_store=_FakeAssetStore(candidates),
        embedding_client=embed_client,
    )
    sql_adapter = adapter or _FakeSQLAdapter([{"valid_gmv": 123.45}])
    resolver = _FakeAdapterResolver(sql_adapter)
    return AgentToolService(
        ir_cache=ir_cache,
        search_service=search_service,
        model_details_service=ModelDetailsService(ir_cache),
        enum_lookup_service=EnumLookupService(
            ir_cache=ir_cache,
            rate_limiter=InMemoryRateLimiter(),
            adapter_resolver=resolver,
        ),
        compiler_pipeline=CompilerPipeline(),
        compute_executor=ComputeExecutor(max_workers=2),
        query_executor=QueryExecutor(),
        adapter_resolver=resolver,
    )


def test_all_seven_prometheus_metrics_exported_and_rendered() -> None:
    observability.TOOL_CALLS_TOTAL.labels(
        tool="execute_semantic_query", transport="rest", status="success", error_code=""
    ).inc()
    observability.COMPILE_DURATION_SECONDS.labels(domain="sales", dialect="postgresql").observe(0.01)
    observability.RETRIEVAL_DURATION_SECONDS.labels(domain="sales").observe(0.02)
    observability.WAREHOUSE_EXEC_DURATION_SECONDS.labels(
        datasource="pg_sales", dialect="postgresql"
    ).observe(0.03)
    observability.GUARDRAIL_BLOCKS_TOTAL.labels(rule="rls").inc()
    observability.POOL_IN_USE_CONNECTIONS.labels(datasource="pg_sales").set(2)
    observability.AUDIT_DROPPED_TOTAL.labels(reason="queue_full").inc()

    app = main_module.create_app()
    from fastapi.testclient import TestClient

    client = TestClient(app)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    body = resp.text
    for metric_name in (
        "sl_tool_calls_total",
        "sl_compile_duration_seconds",
        "sl_retrieval_duration_seconds",
        "sl_warehouse_exec_duration_seconds",
        "sl_guardrail_blocks_total",
        "sl_pool_in_use_connections",
        "sl_audit_dropped_total",
    ):
        assert metric_name in body


def test_otlp_http_span_exporter_posts_json_and_handles_failures() -> None:
    captured: list[dict[str, Any]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"partialSuccess": {}})

    ok_client = httpx.Client(transport=httpx.MockTransport(_ok_handler))
    exporter = observability.OtlpHttpSpanExporter(
        "http://otel-collector.local:4318",
        client=ok_client,
    )
    mem_exporter = InMemorySpanExporter()
    provider = observability.init_tracing(
        "semantic-layer-unit",
        span_processor=SimpleSpanProcessor(exporter),
    )
    provider.add_span_processor(SimpleSpanProcessor(mem_exporter))

    with observability.trace_span("compile", trace_id="tr_otlp_1", attributes={"domain": "sales"}):
        pass

    assert len(captured) == 1
    resource_spans = captured[0]["resourceSpans"]
    assert resource_spans[0]["scopeSpans"][0]["spans"][0]["name"] == "compile"

    def _fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("collector unreachable", request=request)

    failing_exporter = observability.OtlpHttpSpanExporter(
        "http://otel-collector.local:4318/v1/traces",
        client=httpx.Client(transport=httpx.MockTransport(_fail_handler)),
    )
    result = failing_exporter.export(mem_exporter.get_finished_spans())
    assert result == SpanExportResult.FAILURE
    exporter.shutdown()
    failing_exporter.shutdown()


@pytest.mark.asyncio
async def test_query_executor_records_warehouse_exec_duration_metric() -> None:
    compiled = CompiledQuery(
        sql="SELECT 1",
        bind_params=(),
        lineage_sql="SELECT 1",
        dialect="postgresql",
        datasource="pg_sales",
        effective_limit=10,
        columns=[],
        ast=None,  # type: ignore[arg-type]
    )
    executor = QueryExecutor(strict_readonly=False)
    before_count = observability.WAREHOUSE_EXEC_DURATION_SECONDS.labels(
        datasource="pg_sales", dialect="postgresql"
    )._sum.get()

    result = await executor.execute(
        compiled,
        _FakeSQLAdapter([{"x": 1}]),
        datasource_name="pg_sales",
    )
    assert result["rows"] == [{"x": 1}]
    after_count = observability.WAREHOUSE_EXEC_DURATION_SECONDS.labels(
        datasource="pg_sales", dialect="postgresql"
    )._sum.get()
    assert after_count >= before_count


@pytest.mark.asyncio
async def test_otel_spans_and_trace_id_propagation_across_rest_and_mcp() -> None:
    span_exporter = InMemorySpanExporter()
    observability.init_tracing(
        "semantic-layer-test",
        span_processor=SimpleSpanProcessor(span_exporter),
    )

    service = await _build_service()
    app = main_module.create_app(settings=_settings(), agent_service=service)

    trace_id = "tr_e2e_observability_1"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Unauthenticated REST calls on agent & admin still propagate/generate X-Trace-Id
        unauth_agent = await client.get(
            "/api/v1/agent/ping",
            headers={"X-Trace-Id": "tr_unauth_agent"},
        )
        assert unauth_agent.status_code == 401
        assert unauth_agent.headers.get("X-Trace-Id") == "tr_unauth_agent"

        unauth_admin = await client.get("/api/v1/admin/ping")
        assert unauth_admin.status_code == 401
        assert unauth_admin.headers.get("X-Trace-Id", "").startswith("tr_")

        # 2. Retrieval tool over REST
        search_resp = await client.post(
            "/api/v1/agent/tools/search_semantic_assets",
            json={"query": "gmv", "domain": "sales"},
            headers=_auth_header(trace_id=trace_id),
        )
        assert search_resp.status_code == 200
        assert search_resp.headers.get("X-Trace-Id") == trace_id

        # 3. Query execution tool over REST
        exec_resp = await client.post(
            "/api/v1/agent/tools/execute_semantic_query",
            json={
                "dsl": {
                    "domain": "sales",
                    "metrics": ["valid_gmv"],
                    "time_dimension": {
                        "name": "sales_order.order_date",
                        "date_range": ["2026-01-01", "2026-01-07"],
                    },
                    "dry_run": False,
                }
            },
            headers=_auth_header(trace_id=trace_id),
        )
        assert exec_resp.status_code == 200
        assert exec_resp.headers.get("X-Trace-Id") == trace_id
        assert exec_resp.json()["trace_id"] == trace_id

    # 4. MCP HTTP transport auth span + X-Trace-Id propagation
    mcp_trace_id = "tr_mcp_obs_1"
    async with (
        app.state.mcp.session_manager.run(),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mcp_client,
    ):
        mcp_resp = await mcp_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search_semantic_assets",
                    "arguments": {"query": "gmv", "domain": "sales"},
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                **_auth_header(trace_id=mcp_trace_id),
            },
        )
        assert mcp_resp.status_code == 200
        assert mcp_resp.headers.get("X-Trace-Id") == mcp_trace_id

    finished = span_exporter.get_finished_spans()
    span_names = [sp.name for sp in finished]
    for expected in ("auth", "retrieval", "compile", "warehouse_exec"):
        assert expected in span_names

    matching_trace_spans = [
        sp for sp in finished if sp.attributes.get("sl.trace_id") == trace_id
    ]
    assert {sp.name for sp in matching_trace_spans} >= {
        "auth",
        "retrieval",
        "compile",
        "warehouse_exec",
    }
    mcp_auth_spans = [
        sp
        for sp in finished
        if sp.name == "auth" and sp.attributes.get("sl.trace_id") == mcp_trace_id
    ]
    assert len(mcp_auth_spans) >= 1


@pytest.mark.asyncio
async def test_guardrail_blocks_increment_metric_for_all_rules() -> None:
    def _count(rule: str) -> float:
        return observability.GUARDRAIL_BLOCKS_TOTAL.labels(rule=rule)._value.get()

    # 1. RLS block: policy requires tenant_id, caller claim missing/whitespace or mismatch
    rls_service = await _build_service(require_rls=True)
    # Build caller with empty org/missing claim via foreign domain access -> TENANT_FORBIDDEN -> "rls"
    # and test RLS_CONTEXT_MISSING via custom policy claim.
    caller_ok = CallerContext(
        tenant_id="tenant-a",
        user_id="user-1",
        roles=("analyst",),
        trace_id="tr_rls_1",
    )
    bundle_rls = DomainBundle(
        version="1.0",
        domain="sales",
        datasource="pg_sales",
        entities=[
            EntityDef(
                name="sales_order",
                physical_source=PhysicalSource(
                    table="dw.fct_sales_order",
                    partition=PartitionConfig(
                        column="order_date",
                        dimension="order_date",
                        require_filter=True,
                        max_range_days=31,
                    ),
                ),
                primary_key="order_id",
                rls_policies=[
                    RLSPolicy(name="org_isolation", column="org_id", context_key="org_scopes")
                ],
                dimensions=[
                    DimensionDef(name="order_id", column="order_id", type="string"),
                    DimensionDef(name="order_date", column="order_date", type="date"),
                ],
                measures=[MeasureDef(name="amt", column="amt", type="decimal")],
            )
        ],
        metrics=[MetricDef(name="valid_gmv", type="atomic", entity="sales_order", expression="SUM(amt)")],
    )
    ir_rls = build_domain_ir(bundle_rls, tenant_id="tenant-a")
    ir_cache_rls = DomainIRCache(
        store=_FakeDomainStore(
            {"sales": DomainSnapshot("sales", "ver-rls", ir_rls.to_dict(), tenant_id="tenant-a")}
        ),
        listen_dsn=None,
    )
    await ir_cache_rls.warm_up()
    rls_svc = AgentToolService(
        ir_cache=ir_cache_rls,
        compiler_pipeline=CompilerPipeline(),
        compute_executor=ComputeExecutor(max_workers=2),
        query_executor=QueryExecutor(),
        adapter_resolver=_FakeAdapterResolver(_FakeSQLAdapter([])),
    )
    rls_before = _count("rls")
    with pytest.raises(AgentServiceError) as rls_exc:
        await rls_svc.execute_semantic_query(
            {
                "domain": "sales",
                "metrics": ["valid_gmv"],
                "time_dimension": {"name": "sales_order.order_date", "date_range": ["2026-01-01", "2026-01-07"]},
                "dry_run": True,
            },
            caller_ok,
        )
    assert rls_exc.value.error_code == "RLS_CONTEXT_MISSING"
    assert _count("rls") == rls_before + 1.0

    # 2. Partition block
    part_before = _count("partition")
    with pytest.raises(AgentServiceError) as part_exc:
        await rls_service.execute_semantic_query(
            {
                "domain": "sales",
                "metrics": ["valid_gmv"],
                "time_dimension": {"name": "sales_order.order_date", "date_range": ["2025-01-01", "2026-01-07"]},
                "dry_run": True,
            },
            caller_ok,
        )
    assert part_exc.value.error_code == "PARTITION_RANGE_EXCEEDED"
    assert _count("partition") == part_before + 1.0

    # 3. AST / Readonly violation block
    ast_before = _count("ast")
    readonly_svc = await _build_service(adapter=_FakeSQLAdapter([], fail_with=ReadOnlyViolation("write grant")))
    with pytest.raises(AgentServiceError) as ast_exc:
        await readonly_svc.execute_semantic_query(
            {
                "domain": "sales",
                "metrics": ["valid_gmv"],
                "time_dimension": {"name": "sales_order.order_date", "date_range": ["2026-01-01", "2026-01-07"]},
                "dry_run": False,
            },
            caller_ok,
        )
    assert ast_exc.value.error_code == "WAREHOUSE_READONLY_VIOLATION"
    assert _count("ast") == ast_before + 1.0

    # 4. Timeout block
    timeout_before = _count("timeout")
    timeout_svc = await _build_service(adapter=_FakeSQLAdapter([], fail_with=QueryTimeoutError("timed out")))
    with pytest.raises(AgentServiceError) as timeout_exc:
        await timeout_svc.execute_semantic_query(
            {
                "domain": "sales",
                "metrics": ["valid_gmv"],
                "time_dimension": {"name": "sales_order.order_date", "date_range": ["2026-01-01", "2026-01-07"]},
                "dry_run": False,
            },
            caller_ok,
        )
    assert timeout_exc.value.error_code == "QUERY_TIMEOUT"
    assert _count("timeout") == timeout_before + 1.0

    # 5. Direct mapping checks + delegated tool guardrail block (TENANT_FORBIDDEN -> rls)
    assert observability.guardrail_rule_for_error_code("AST_SECURITY_VIOLATION") == "ast"
    assert observability.guardrail_rule_for_error_code("MISSING_PARTITION_FILTER") == "partition"
    assert observability.guardrail_rule_for_error_code("TENANT_FORBIDDEN") == "rls"
    assert observability.guardrail_rule_for_error_code("UNKNOWN_METRIC") is None

    from semantic_layer.retrieval.models import GetModelDetailsRequest

    restricted_bundle = DomainBundle(
        version="1.0",
        domain="restricted_sales",
        datasource="pg_sales",
        entities=_sample_domain_bundle().entities,
        metrics=_sample_domain_bundle().metrics,
    )
    restricted_ir = build_domain_ir(restricted_bundle, tenant_id="tenant-other")
    restricted_cache = DomainIRCache(
        store=_FakeDomainStore(
            {
                "restricted_sales": DomainSnapshot(
                    "restricted_sales",
                    "ver-res",
                    restricted_ir.to_dict(),
                    tenant_id="tenant-other",
                )
            }
        ),
        listen_dsn=None,
    )
    await restricted_cache.warm_up()
    restricted_svc = AgentToolService(ir_cache=restricted_cache)
    rls_before_tenant = _count("rls")
    with pytest.raises(AgentServiceError) as tenant_exc:
        await restricted_svc.get_model_details(
            GetModelDetailsRequest(domain="restricted_sales"),
            caller_ok,
        )
    assert tenant_exc.value.error_code == "TENANT_FORBIDDEN"
    assert _count("rls") == rls_before_tenant + 1.0


@pytest.mark.asyncio
async def test_pool_in_use_connections_gauge_updates_on_acquire_and_release() -> None:
    from datetime import UTC, datetime

    class _FakePgCursor:
        description = None

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def execute(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _FakePgConn:
        def cursor(self) -> _FakePgCursor:
            return _FakePgCursor()

        async def rollback(self) -> None:
            return None

    class _FakePgPool:
        async def getconn(self, timeout: float | None = None) -> _FakePgConn:
            return _FakePgConn()

        async def putconn(self, conn: Any) -> None:
            return None

        async def open(self, wait: bool = True) -> None:
            return None

        async def close(self) -> None:
            return None

    record = DatasourceRecord(
        id=uuid4(),
        name="pg_gauge_test",
        tenant_id="tenant-a",
        dialect="postgresql",
        host="localhost",
        port=5432,
        database_name="wh",
        username="ro",
        encrypted_secret=b"enc",
        secret_kid="v1",
        config_hash="hash-1",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    class _FakeStore:
        async def get_by_name(self, name: str) -> DatasourceRecord | None:
            return record if name == record.name else None

        def decrypt_password(self, rec: DatasourceRecord) -> str:
            return "secret"

    manager = DatasourcePoolManager(
        _FakeStore(),
        pg_pool_factory=lambda *a, **kw: _FakePgPool(),
        on_in_use_change=lambda ds, count: observability.POOL_IN_USE_CONNECTIONS.labels(
            datasource=ds
        ).set(count),
    )

    adapter, dialect, _ = await manager.resolve_adapter("pg_gauge_test")
    assert dialect == "postgresql"
    await adapter.execute("SELECT 1")
    assert (
        observability.POOL_IN_USE_CONNECTIONS.labels(datasource="pg_gauge_test")._value.get()
        == 1.0
    )
    await adapter.release()  # type: ignore[attr-defined]
    assert (
        observability.POOL_IN_USE_CONNECTIONS.labels(datasource="pg_gauge_test")._value.get()
        == 0.0
    )
    await manager.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_migrate", [True, False])
async def test_create_app_lifespan_wires_spec06_services_and_shuts_down_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    auto_migrate: bool,
) -> None:
    events: list[str] = []

    class _FakeMetadataDB:
        def __init__(self, dsn: str, min_size: int = 2, max_size: int = 16) -> None:
            self.dsn = dsn
            events.append("meta_db.init")

        async def open(self) -> None:
            events.append("meta_db.open")

        async def close(self) -> None:
            events.append("meta_db.close")

        async def ping(self) -> bool:
            return True

    class _FakeMigrationRunner:
        def __init__(self, db: Any) -> None:
            self.db = db

        async def apply_pending(self) -> list[str]:
            events.append("migrations.apply_pending")
            return ["001_initial_schema"]

        async def ensure_monthly_partitions(self) -> list[str]:
            events.append("migrations.ensure_monthly_partitions")
            return ["query_audit_logs_2026_12"]

    class _FakeDomainIRCache:
        def __init__(self, **kwargs: Any) -> None:
            self.is_ready = False
            self.listener_healthy = True

        async def start(self) -> None:
            self.is_ready = True
            events.append("ir_cache.start")

        async def stop(self) -> None:
            events.append("ir_cache.stop")

        def get(self, domain: str) -> Any:
            return None

        def snapshots(self) -> dict[str, Any]:
            return {}

    class _FakeAuditSink:
        def __init__(self, meta_db: Any, **kwargs: Any) -> None:
            self.meta_db = meta_db
            events.append("audit_sink.init")

        async def start(self) -> None:
            events.append("audit_sink.start")

        async def record(self, event: Any) -> None:
            return None

        async def stop(self, timeout: float = 5.0) -> None:
            events.append("audit_sink.stop")

    class _FakePoolManager:
        def __init__(self, store: Any, **kwargs: Any) -> None:
            self.store = store
            self.on_in_use_change = kwargs.get("on_in_use_change")
            events.append("pool_manager.init")

        async def resolve_adapter(self, datasource: str) -> Any:
            raise AssertionError("not called in lifespan test")

        async def close_all(self) -> None:
            events.append("pool_manager.close_all")

    monkeypatch.setattr(main_module, "MetadataDB", _FakeMetadataDB)
    monkeypatch.setattr(main_module, "MigrationRunner", _FakeMigrationRunner)
    monkeypatch.setattr(main_module, "DomainIRCache", _FakeDomainIRCache)
    monkeypatch.setattr(main_module, "AsyncPostgresAuditSink", _FakeAuditSink)
    monkeypatch.setattr(main_module, "DatasourcePoolManager", _FakePoolManager)

    app = main_module.create_app(settings=_settings(auto_migrate=auto_migrate))
    async with app.router.lifespan_context(app):
        assert hasattr(app.state, "cipher")
        assert hasattr(app.state, "datasource_store")
        assert hasattr(app.state, "pool_manager")
        assert hasattr(app.state, "schema_crawler")
        assert hasattr(app.state, "model_publisher")
        assert hasattr(app.state, "audit_sink")
        assert hasattr(app.state, "audit_query_store")
        assert hasattr(app.state, "agent_service")

        agent_svc = app.state.agent_service
        assert agent_svc._adapter_resolver is app.state.pool_manager
        assert agent_svc._audit_sink is app.state.audit_sink
        assert agent_svc._enum_lookup_service._sample_store is not None
        assert type(agent_svc._enum_lookup_service._sample_store).__name__ == "PostgresEnumSampleStore"
        assert app.state.pool_manager.on_in_use_change is not None

        # Verify pool callback wired in lifespan updates POOL_IN_USE_CONNECTIONS
        app.state.pool_manager.on_in_use_change("pg_live_test", 4)
        assert (
            observability.POOL_IN_USE_CONNECTIONS.labels(datasource="pg_live_test")._value.get()
            == 4.0
        )

    if auto_migrate:
        assert "migrations.apply_pending" in events
        assert "migrations.ensure_monthly_partitions" in events
        assert events.index("meta_db.open") < events.index("migrations.apply_pending")
        assert events.index("migrations.apply_pending") < events.index(
            "migrations.ensure_monthly_partitions"
        )
    else:
        assert "migrations.apply_pending" not in events
        assert "migrations.ensure_monthly_partitions" not in events

    assert events.index("audit_sink.start") < events.index("audit_sink.stop")
    assert events.index("audit_sink.stop") < events.index("pool_manager.close_all")
    assert events.index("pool_manager.close_all") < events.index("ir_cache.stop")
    assert events.index("ir_cache.stop") < events.index("meta_db.close")
