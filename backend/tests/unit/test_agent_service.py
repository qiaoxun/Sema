from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import HTTPException

from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.compute import ComputeExecutor
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import (
    DimensionDef,
    DomainBundle,
    EntityDef,
    MeasureDef,
    MetricDef,
    PartitionConfig,
    PhysicalSource,
    RelationshipDef,
    RLSPolicy,
)
from semantic_layer.execution.executor import (
    AsyncSQLAdapter,
    QueryExecutor,
    QueryTimeoutError,
)
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.models import (
    ExplainQueryLineageRequest,
    GetModelDetailsRequest,
    LookupDimensionValuesRequest,
    SearchAssetsRequest,
)
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.retrieval.search import (
    HybridSearchService,
    SemanticAssetCandidate,
    SemanticAssetStore,
)
from semantic_layer.service import (
    AgentServiceError,
    AgentToolService,
    AuditEvent,
    NoopAuditSink,
)
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot


def _caller(
    tenant_id: str = "tenant-a",
    *,
    user_id: str = "user-1",
    roles: tuple[str, ...] = ("analyst",),
    org_scopes: tuple[str, ...] = ("org-east",),
    can_view_compiled_sql: bool = True,
    allow_unbounded_partition_scan: bool = False,
    trace_id: str = "tr_test_task5",
) -> CallerContext:
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        org_scopes=org_scopes,
        can_view_compiled_sql=can_view_compiled_sql,
        allow_unbounded_partition_scan=allow_unbounded_partition_scan,
        trace_id=trace_id,
    )


@dataclass
class _FakeDomainStore:
    snapshots_map: dict[str, DomainSnapshot]

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return list(self.snapshots_map.values())

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.snapshots_map.get(domain)

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {k: v.version_id for k, v in self.snapshots_map.items()}


async def _make_cache(
    bundles: list[DomainBundle],
    tenant_ids: dict[str, str] | None = None,
) -> DomainIRCache:
    snaps: dict[str, DomainSnapshot] = {}
    for idx, bundle in enumerate(bundles, start=1):
        resolved_tenant = (tenant_ids or {}).get(bundle.domain, "tenant-a")
        ir = build_domain_ir(bundle, tenant_id=resolved_tenant)
        snaps[bundle.domain] = DomainSnapshot(
            domain=bundle.domain,
            version_id=f"00000000-0000-0000-0000-00000000000{idx}",
            compiled_ir=ir.to_dict(),
            tenant_id=resolved_tenant,
        )
    cache = DomainIRCache(store=_FakeDomainStore(snaps), listen_dsn=None)
    await cache.warm_up()
    return cache


def _sales_bundle(
    *,
    domain: str = "sales",
    datasource: str = "prod_doris",
    metric_name: str = "valid_gmv",
) -> DomainBundle:
    return DomainBundle(
        version="1.0.0",
        domain=domain,
        display_name=f"{domain.title()} Analytics",
        datasource=datasource,
        timezone="Asia/Shanghai",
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
                        bypass_roles=["rls_admin"],
                    ),
                    RLSPolicy(
                        name="org_scope",
                        column="org_id",
                        context_key="org_scopes",
                        operator="in",
                    ),
                ],
                measures=[
                    MeasureDef(name="total_amount", column="total_amount", type="decimal"),
                ],
                dimensions=[
                    DimensionDef(name="order_date", column="order_date", type="date"),
                    DimensionDef(
                        name="region",
                        column="region_code",
                        type="string",
                        enum_mapping={"EAST_CHINA": ["华东", "华东区"]},
                        allow_live_lookup=True,
                    ),
                    DimensionDef(name="customer_id", column="customer_id", type="string"),
                ],
                relationships=[
                    RelationshipDef(
                        name="to_customer",
                        target_entity="customer",
                        cardinality="many_to_one",
                        join_on="sales_order.customer_id = customer.id",
                    )
                ],
            ),
            EntityDef(
                name="customer",
                display_name="Customer",
                physical_source=PhysicalSource(table="dim.customer"),
                primary_key="id",
                rls_policies=[
                    RLSPolicy(
                        name="customer_tenant_scope",
                        column="tenant_id",
                        context_key="tenant_id",
                        operator="eq",
                    )
                ],
                dimensions=[
                    DimensionDef(name="industry", column="industry", type="string"),
                ],
            ),
        ],
        metrics=[
            MetricDef(
                name=metric_name,
                display_name="Valid GMV",
                type="atomic",
                entity="sales_order",
                expression="SUM(total_amount)",
            )
        ],
    )


class _FakeAdapter:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.rows = rows if rows is not None else []
        self.error = error
        self.executed: list[tuple[str, Sequence[Any]]] = []

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        self.executed.append((sql, list(params)))
        if sql.startswith(("SET ", "SELECT CONNECTION_ID")):
            return []
        if self.error is not None:
            raise self.error
        return self.rows


class _FakeAdapterResolver(WarehouseAdapterResolver):
    def __init__(
        self,
        adapters: dict[str, tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]],
    ) -> None:
        self._adapters = adapters
        self.resolved_datasources: list[str] = []

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]:
        self.resolved_datasources.append(datasource)
        if datasource not in self._adapters:
            raise KeyError(f"Unknown datasource: {datasource}")
        return self._adapters[datasource]


class _RecordingAuditSink:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[AuditEvent] = []
        self._fail = fail

    async def record(self, event: AuditEvent) -> None:
        if self._fail:
            raise RuntimeError("audit storage unavailable")
        self.events.append(event)


class _FakeAssetStore(SemanticAssetStore):
    async def search_candidates(
        self,
        *,
        version_ids: Sequence[str],
        tokenized_query: str,
        raw_query: str,
        query_embedding: Sequence[float] | None,
        asset_types: Sequence[Any],
        candidate_limit: int,
    ) -> list[SemanticAssetCandidate]:
        return []


def _build_service(
    cache: DomainIRCache,
    *,
    adapter_resolver: WarehouseAdapterResolver | None = None,
    audit_sink: Any = None,
    query_executor: QueryExecutor | None = None,
    rate_limiter: InMemoryRateLimiter | None = None,
) -> AgentToolService:
    return AgentToolService(
        ir_cache=cache,
        search_service=HybridSearchService(ir_cache=cache, asset_store=_FakeAssetStore()),
        model_details_service=ModelDetailsService(cache),
        enum_lookup_service=EnumLookupService(
            ir_cache=cache,
            rate_limiter=rate_limiter,
            adapter_resolver=adapter_resolver,
        ),
        compiler_pipeline=CompilerPipeline(),
        compute_executor=ComputeExecutor(max_workers=2),
        query_executor=query_executor or QueryExecutor(query_timeout_seconds=30.0),
        adapter_resolver=adapter_resolver,
        audit_sink=audit_sink or NoopAuditSink(),
    )


def test_agent_service_error_convenience_and_http_exception() -> None:
    from semantic_layer.retrieval.models import AgentToolErrorPayload

    payload = AgentToolErrorPayload(
        error_code="TENANT_FORBIDDEN",
        http_status=403,
        retryable_by_agent=False,
        message="Forbidden",
        details={"domain": "finance"},
        suggested_fix="Choose an allowed domain.",
        trace_id="tr_err_1",
    )
    err = AgentServiceError(payload)
    assert err.http_status == 403
    assert err.error_code == "TENANT_FORBIDDEN"
    assert err.to_dict() == {
        "error_code": "TENANT_FORBIDDEN",
        "http_status": 403,
        "retryable_by_agent": False,
        "message": "Forbidden",
        "details": {"domain": "finance"},
        "suggested_fix": "Choose an allowed domain.",
        "trace_id": "tr_err_1",
    }
    http_exc = err.to_http_exception()
    assert isinstance(http_exc, HTTPException)
    assert http_exc.status_code == 403
    assert http_exc.detail["trace_id"] == "tr_err_1"


@pytest.mark.asyncio
async def test_execute_semantic_query_live_execution_and_audit() -> None:
    cache = await _make_cache([_sales_bundle(datasource="prod_doris")])
    adapter = _FakeAdapter(
        rows=[{"to_customer.industry": "Retail", "valid_gmv": "1250000.50"}]
    )
    resolver = _FakeAdapterResolver(
        {"prod_doris": (adapter, "doris", ("SELECT",))}
    )
    audit = _RecordingAuditSink()
    service = _build_service(cache, adapter_resolver=resolver, audit_sink=audit)

    resp = await service.execute_semantic_query(
        {
            "domain": "sales",
            "metrics": ["valid_gmv"],
            "dimensions": ["to_customer.industry"],
            "time_dimension": {
                "name": "sales_order.order_date",
                "granularity": "none",
                "date_range": ["2026-01-01", "2026-01-31"],
            },
            "filters": [
                {"field": "sales_order.region", "operator": "eq", "value": "华东区"}
            ],
            "limit": 100,
        },
        _caller(tenant_id="tenant-a", org_scopes=("org-east",), trace_id="tr_live_1"),
    )

    assert resp.query_id.startswith("qry_")
    assert resp.trace_id == "tr_live_1"
    assert resp.dry_run is False
    assert resp.row_count == 1
    assert resp.rows == [{"to_customer.industry": "Retail", "valid_gmv": "1250000.50"}]
    assert resp.is_truncated is False
    assert resp.truncation_reason is None
    assert resp.execution_time_ms >= 0
    assert [c.name for c in resp.columns] == ["to_customer.industry", "valid_gmv"]
    assert resp.lineage_summary.datasource == "prod_doris"
    assert resp.lineage_summary.compiled_sql is not None
    assert "valid_gmv" in resp.lineage_summary.metric_definitions

    applied = resp.lineage_summary.applied_filters
    assert "[RLS] sales_order.tenant_id = '<redacted>'" in applied
    assert "[RLS] sales_order.org_id = '<redacted>'" in applied
    assert "[RLS] customer.tenant_id = '<redacted>'" in applied
    joined_applied = " ".join(applied)
    assert "tenant-a" not in joined_applied
    assert "org-east" not in joined_applied

    assert resolver.resolved_datasources == ["prod_doris"]
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event.query_id == resp.query_id
    assert event.trace_id == "tr_live_1"
    assert event.tool_name == "execute_semantic_query"
    assert event.domain_name == "sales"
    assert event.datasource == "prod_doris"
    assert event.status == "success"
    assert event.row_count == 1
    assert event.is_truncated is False
    assert event.compile_ms is not None and event.compile_ms >= 0
    assert event.exec_ms is not None and event.exec_ms >= 0
    assert event.compiled_sql is not None
    assert "%s" in event.compiled_sql
    assert "tenant-a" not in event.compiled_sql
    assert "org-east" not in event.compiled_sql


@pytest.mark.asyncio
async def test_execute_semantic_query_domain_resolution_and_tenant_checks() -> None:
    bundles = [
        _sales_bundle(domain="sales_a", datasource="pg_a", metric_name="gmv"),
        _sales_bundle(domain="sales_b", datasource="pg_b", metric_name="gmv"),
        _sales_bundle(
            domain="finance_secret",
            datasource="pg_fin",
            metric_name="ebitda",
        ),
        _sales_bundle(
            domain="marketing",
            datasource="pg_mkt",
            metric_name="ad_spend",
        ),
    ]
    cache = await _make_cache(bundles, tenant_ids={"finance_secret": "tenant-vip"})
    adapter = _FakeAdapter(rows=[{"ad_spend": "500"}])
    resolver = _FakeAdapterResolver({"pg_mkt": (adapter, "postgresql", ("SELECT",))})
    audit = _RecordingAuditSink()
    service = _build_service(cache, adapter_resolver=resolver, audit_sink=audit)

    # 1. Unique visible domain auto-resolved when domain is None
    resp = await service.execute_semantic_query(
        {
            "metrics": ["ad_spend"],
            "time_dimension": {
                "name": "sales_order.order_date",
                "granularity": "none",
                "date_range": ["2026-01-01", "2026-01-07"],
            },
        },
        _caller(tenant_id="tenant-a", trace_id="tr_auto_1"),
    )
    assert resp.lineage_summary.datasource == "pg_mkt"

    # 2. Ambiguous domain (>1 visible domains define 'gmv') -> 422 AMBIGUOUS_DOMAIN
    with pytest.raises(AgentServiceError) as exc_amb:
        await service.execute_semantic_query(
            {"metrics": ["gmv"], "dry_run": True},
            _caller(tenant_id="tenant-a", trace_id="tr_amb_1"),
        )
    assert exc_amb.value.http_status == 422
    assert exc_amb.value.error_code == "AMBIGUOUS_DOMAIN"
    assert exc_amb.value.error.trace_id == "tr_amb_1"
    assert sorted(exc_amb.value.error.details["candidate_domains"]) == ["sales_a", "sales_b"]

    # 3. Metric only in restricted domain when domain=None -> 422 UNKNOWN_METRIC (no existence leak)
    with pytest.raises(AgentServiceError) as exc_unk_m:
        await service.execute_semantic_query(
            {"metrics": ["ebitda"], "dry_run": True},
            _caller(tenant_id="tenant-a", trace_id="tr_unk_m"),
        )
    assert exc_unk_m.value.http_status == 422
    assert exc_unk_m.value.error_code == "UNKNOWN_METRIC"

    # 4. Explicit restricted domain -> 403 TENANT_FORBIDDEN + blocked audit event
    with pytest.raises(AgentServiceError) as exc_forb:
        await service.execute_semantic_query(
            {"domain": "finance_secret", "metrics": ["ebitda"], "dry_run": True},
            _caller(tenant_id="tenant-a", trace_id="tr_forb_1"),
        )
    assert exc_forb.value.http_status == 403
    assert exc_forb.value.error_code == "TENANT_FORBIDDEN"
    assert audit.events[-1].status == "blocked"
    assert audit.events[-1].error_code == "TENANT_FORBIDDEN"

    # 5. Explicit missing domain -> 422 UNKNOWN_DOMAIN
    with pytest.raises(AgentServiceError) as exc_unk_d:
        await service.execute_semantic_query(
            {"domain": "nonexistent", "metrics": ["ad_spend"], "dry_run": True},
            _caller(tenant_id="tenant-a", trace_id="tr_unk_d"),
        )
    assert exc_unk_d.value.http_status == 422
    assert exc_unk_d.value.error_code == "UNKNOWN_DOMAIN"


@pytest.mark.asyncio
async def test_execute_semantic_query_dry_run_skips_execution_and_enforces_guards() -> None:
    cache = await _make_cache([_sales_bundle(datasource="prod_mysql")])
    adapter = _FakeAdapter(rows=[{"valid_gmv": "999"}])
    resolver = _FakeAdapterResolver(
        {"prod_mysql": (adapter, "mysql", ("SELECT",))}
    )
    audit = _RecordingAuditSink()
    service = _build_service(cache, adapter_resolver=resolver, audit_sink=audit)

    # dry_run still enforces PartitionGuard
    with pytest.raises(AgentServiceError) as exc_part:
        await service.execute_semantic_query(
            {"domain": "sales", "metrics": ["valid_gmv"], "dry_run": True},
            _caller(trace_id="tr_dry_part"),
        )
    assert exc_part.value.http_status == 422
    assert exc_part.value.error_code == "MISSING_PARTITION_FILTER"
    assert adapter.executed == []

    # dry_run still enforces RLSInjector
    with pytest.raises(AgentServiceError) as exc_rls:
        await service.execute_semantic_query(
            {
                "domain": "sales",
                "metrics": ["valid_gmv"],
                "time_dimension": {
                    "name": "sales_order.order_date",
                    "granularity": "none",
                    "date_range": ["2026-01-01", "2026-01-10"],
                },
                "dry_run": True,
            },
            _caller(org_scopes=(), trace_id="tr_dry_rls"),
        )
    assert exc_rls.value.http_status == 403
    assert exc_rls.value.error_code == "RLS_CONTEXT_MISSING"
    assert adapter.executed == []

    # Valid dry_run compiles in datasource dialect ('mysql') and skips execution
    resp = await service.execute_semantic_query(
        {
            "domain": "sales",
            "metrics": ["valid_gmv"],
            "time_dimension": {
                "name": "sales_order.order_date",
                "granularity": "none",
                "date_range": ["2026-01-01", "2026-01-10"],
            },
            "dry_run": True,
        },
        _caller(trace_id="tr_dry_ok"),
    )
    assert resp.dry_run is True
    assert resp.rows == []
    assert resp.row_count == 0
    assert resp.is_truncated is False
    assert resp.truncation_reason is None
    assert resp.execution_time_ms == 0
    assert adapter.executed == []
    assert resolver.resolved_datasources == ["prod_mysql", "prod_mysql", "prod_mysql"]
    assert "`" in (resp.lineage_summary.compiled_sql or "")
    assert audit.events[-1].status == "success"
    assert audit.events[-1].exec_ms == 0
    assert audit.events[-1].row_count == 0


@pytest.mark.asyncio
async def test_execute_semantic_query_sql_visibility_and_rls_bypass() -> None:
    cache = await _make_cache([_sales_bundle(datasource="prod_pg")])
    adapter = _FakeAdapter(rows=[{"valid_gmv": "10"}])
    resolver = _FakeAdapterResolver(
        {"prod_pg": (adapter, "postgresql", ("SELECT",))}
    )
    service = _build_service(cache, adapter_resolver=resolver)

    resp = await service.execute_semantic_query(
        {
            "domain": "sales",
            "metrics": ["valid_gmv"],
            "time_dimension": {
                "name": "sales_order.order_date",
                "granularity": "none",
                "date_range": ["2026-01-01", "2026-01-05"],
            },
            "dry_run": True,
        },
        _caller(
            roles=("rls_admin",),
            can_view_compiled_sql=False,
            trace_id="tr_hide_sql",
        ),
    )

    assert resp.lineage_summary.compiled_sql is None
    applied = resp.lineage_summary.applied_filters
    assert "[RLS] sales_order.tenant_id = '<redacted>'" not in applied
    assert "[RLS] sales_order.org_id = '<redacted>'" in applied


@pytest.mark.asyncio
async def test_execute_semantic_query_invalid_dsl_and_audit_redaction() -> None:
    cache = await _make_cache([_sales_bundle(datasource="prod_pg")])
    audit = _RecordingAuditSink()
    service = _build_service(cache, audit_sink=audit)

    with pytest.raises(AgentServiceError) as exc_info:
        await service.execute_semantic_query(
            {
                "domain": "sales",
                "metrics": ["valid_gmv"],
                "tenant_id": "spoofed_tenant",
                "password": "my_secret_password",
                "compiled_sql": "SELECT * FROM users",
            },
            _caller(trace_id="tr_invalid_dsl"),
        )

    assert exc_info.value.http_status == 422
    assert exc_info.value.error_code == "INVALID_DSL"
    assert exc_info.value.error.trace_id == "tr_invalid_dsl"
    assert len(audit.events) == 1
    ev = audit.events[0]
    assert ev.status == "validation_error"
    assert ev.error_code == "INVALID_DSL"
    serialized = ev.model_dump_json()
    assert "spoofed_tenant" not in serialized
    assert "my_secret_password" not in serialized
    assert "SELECT * FROM users" not in serialized


@pytest.mark.asyncio
async def test_execute_semantic_query_timeout_readonly_and_sanitized_db_error() -> None:
    cache = await _make_cache([_sales_bundle(datasource="prod_pg")])
    dsl = {
        "domain": "sales",
        "metrics": ["valid_gmv"],
        "time_dimension": {
            "name": "sales_order.order_date",
            "granularity": "none",
            "date_range": ["2026-01-01", "2026-01-05"],
        },
    }

    # 1. Timeout
    timeout_adapter = _FakeAdapter(error=QueryTimeoutError("canceling statement due to statement timeout"))
    audit_timeout = _RecordingAuditSink()
    svc_timeout = _build_service(
        cache,
        adapter_resolver=_FakeAdapterResolver({"prod_pg": (timeout_adapter, "postgresql", ("SELECT",))}),
        audit_sink=audit_timeout,
    )
    with pytest.raises(AgentServiceError) as exc_to:
        await svc_timeout.execute_semantic_query(dsl, _caller(trace_id="tr_timeout"))
    assert exc_to.value.http_status == 504
    assert exc_to.value.error_code == "QUERY_TIMEOUT"
    assert exc_to.value.error.retryable_by_agent is True
    assert exc_to.value.error.trace_id == "tr_timeout"
    assert audit_timeout.events[-1].status == "timeout"

    # 2. ReadOnlyViolation
    ro_adapter = _FakeAdapter()
    audit_ro = _RecordingAuditSink()
    svc_ro = _build_service(
        cache,
        adapter_resolver=_FakeAdapterResolver({"prod_pg": (ro_adapter, "postgresql", ("SELECT", "INSERT"))}),
        audit_sink=audit_ro,
    )
    with pytest.raises(AgentServiceError) as exc_ro:
        await svc_ro.execute_semantic_query(dsl, _caller(trace_id="tr_ro"))
    assert exc_ro.value.http_status == 403
    assert exc_ro.value.error_code == "WAREHOUSE_READONLY_VIOLATION"
    assert exc_ro.value.error.retryable_by_agent is False
    assert audit_ro.events[-1].status == "blocked"

    # 3. Unexpected DB exception with DSN, password, and SQL
    leaky_exc = RuntimeError(
        "connection failed: postgresql://admin:s3cr3t_pw@db.internal:5432/prod "
        "while running SELECT total_amount FROM dwd.sales_order WHERE tenant_id = 't1'"
    )
    err_adapter = _FakeAdapter(error=leaky_exc)
    audit_err = _RecordingAuditSink()
    svc_err = _build_service(
        cache,
        adapter_resolver=_FakeAdapterResolver({"prod_pg": (err_adapter, "postgresql", ("SELECT",))}),
        audit_sink=audit_err,
    )
    with pytest.raises(AgentServiceError) as exc_db:
        await svc_err.execute_semantic_query(dsl, _caller(trace_id="tr_db_err"))
    assert exc_db.value.http_status == 502
    assert exc_db.value.error_code == "WAREHOUSE_EXECUTION_ERROR"
    assert exc_db.value.error.trace_id == "tr_db_err"

    dumped = str(exc_db.value.to_dict())
    for secret in ("s3cr3t_pw", "postgresql://", "db.internal", "SELECT total_amount"):
        assert secret not in dumped
        assert secret not in audit_err.events[-1].model_dump_json()
    assert audit_err.events[-1].status == "db_error"


@pytest.mark.asyncio
async def test_audit_sink_failure_never_breaks_query_response() -> None:
    cache = await _make_cache([_sales_bundle(datasource="prod_pg")])
    adapter = _FakeAdapter(rows=[{"valid_gmv": "42"}])
    resolver = _FakeAdapterResolver({"prod_pg": (adapter, "postgresql", ("SELECT",))})
    failing_audit = _RecordingAuditSink(fail=True)
    service = _build_service(cache, adapter_resolver=resolver, audit_sink=failing_audit)

    resp = await service.execute_semantic_query(
        {
            "domain": "sales",
            "metrics": ["valid_gmv"],
            "time_dimension": {
                "name": "sales_order.order_date",
                "granularity": "none",
                "date_range": ["2026-01-01", "2026-01-05"],
            },
        },
        _caller(trace_id="tr_audit_fail"),
    )
    assert resp.row_count == 1
    assert resp.rows == [{"valid_gmv": "42"}]


@pytest.mark.asyncio
async def test_delegated_tools_and_explain_query_lineage() -> None:
    cache = await _make_cache([_sales_bundle()], tenant_ids={"sales": "tenant-vip"})
    rate_limiter = InMemoryRateLimiter(capacity=1, refill_per_sec=0.01, clock=lambda: 100.0)
    adapter = _FakeAdapter(rows=[{"region_code": "EAST_CHINA"}])
    resolver = _FakeAdapterResolver({"prod_doris": (adapter, "doris", ("SELECT",))})
    audit = _RecordingAuditSink()
    service = _build_service(
        cache,
        adapter_resolver=resolver,
        audit_sink=audit,
        rate_limiter=rate_limiter,
    )

    # search_semantic_assets normalizes DSLValidationError -> AgentServiceError(403)
    with pytest.raises(AgentServiceError) as exc_search:
        await service.search_semantic_assets(
            SearchAssetsRequest(query="gmv", domain="sales"),
            _caller(tenant_id="tenant-other", trace_id="tr_search_403"),
        )
    assert exc_search.value.http_status == 403
    assert exc_search.value.error_code == "TENANT_FORBIDDEN"
    assert exc_search.value.error.trace_id == "tr_search_403"

    # get_model_details succeeds for authorized tenant and normalizes errors
    details_resp = await service.get_model_details(
        GetModelDetailsRequest(domain="sales", entity_names=["sales_order"]),
        _caller(tenant_id="tenant-vip", trace_id="tr_details_ok"),
    )
    assert details_resp.entities[0].name == "sales_order"

    with pytest.raises(AgentServiceError) as exc_details:
        await service.get_model_details(
            GetModelDetailsRequest(domain="sales", entity_names=["missing_ent"]),
            _caller(tenant_id="tenant-vip", trace_id="tr_details_422"),
        )
    assert exc_details.value.http_status == 422
    assert exc_details.value.error_code == "UNKNOWN_ENTITY"
    assert exc_details.value.error.trace_id == "tr_details_422"

    # First live lookup consumes the 1 token; second hits 429 RATE_LIMITED
    first_lookup = await service.lookup_dimension_values(
        LookupDimensionValuesRequest(
            entity="sales_order",
            dimension="region",
            keyword="未知",
            limit=5,
            domain="sales",
        ),
        _caller(tenant_id="tenant-vip", trace_id="tr_rate_ok"),
    )
    assert first_lookup.matches[0].value == "EAST_CHINA"

    with pytest.raises(AgentServiceError) as exc_rate:
        await service.lookup_dimension_values(
            LookupDimensionValuesRequest(
                entity="sales_order",
                dimension="region",
                keyword="未知",
                limit=5,
                domain="sales",
            ),
            _caller(tenant_id="tenant-vip", trace_id="tr_rate_429"),
        )
    assert exc_rate.value.http_status == 429
    assert exc_rate.value.error_code == "RATE_LIMITED"
    assert exc_rate.value.error.trace_id == "tr_rate_429"
    assert audit.events[-1].status == "rate_limited"

    # explain_query_lineage raises 501 FEATURE_NOT_AVAILABLE
    with pytest.raises(AgentServiceError) as exc_lineage:
        await service.explain_query_lineage(
            ExplainQueryLineageRequest(query_id="qry_123"),
            _caller(tenant_id="tenant-vip", trace_id="tr_lineage_501"),
        )
    assert exc_lineage.value.http_status == 501
    assert exc_lineage.value.error_code == "FEATURE_NOT_AVAILABLE"
    assert exc_lineage.value.error.retryable_by_agent is False
    assert exc_lineage.value.error.trace_id == "tr_lineage_501"
