from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
import sqlglot

from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.ast_guard import ASTGuard
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import (
    DimensionDef,
    DomainBundle,
    EntityDef,
    EntityExploratoryPolicy,
    ExploratoryQueryPolicy,
    MeasureDef,
    MetricDef,
    PartitionConfig,
    PhysicalSource,
    RelationshipDef,
    RLSPolicy,
)
from semantic_layer.execution.executor import QueryExecutor, QueryTimeoutError
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    EnumSampleStore,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.models import (
    GetModelDetailsRequest,
    LookupDimensionValuesRequest,
)
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter, RateLimitExceeded
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot


def _caller(
    tenant_id: str = "tenant-a",
    *,
    user_id: str = "user-1",
    roles: tuple[str, ...] = ("analyst",),
    org_scopes: tuple[str, ...] = ("org-east",),
) -> CallerContext:
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        org_scopes=org_scopes,
        trace_id="tr_test_task4",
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
        resolved_tenant = (tenant_ids or {}).get(
            bundle.domain,
            "tenant-vip" if bundle.domain == "finance" else "tenant-a",
        )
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


def _sales_bundle(*, virtual_view: bool = False) -> DomainBundle:
    region_mapping = {
        "EAST_CHINA": ["华东", "华东区"],
        "NORTH_CHINA": ["华北", "华北区"],
        "SOUTH_CHINA": ["华南", "华南区"],
        "EAST_OVERSEAS": ["海外华东"],
    }
    physical_source = (
        PhysicalSource(
            virtual_view="SELECT id, tenant_id, org_id, region_code, city, order_date, dt, total_amount FROM dwd_sales_order",
            partition=PartitionConfig(
                column="dt",
                dimension="order_date",
                physical_format="date",
                require_filter=True,
                max_range_days=90,
            ),
        )
        if virtual_view
        else PhysicalSource(
            table="dwd.sales_order",
            partition=PartitionConfig(
                column="dt",
                dimension="order_date",
                physical_format="date",
                require_filter=True,
                max_range_days=90,
            ),
        )
    )
    return DomainBundle(
        version="1.0.0",
        domain="sales",
        display_name="Sales Analytics",
        datasource="prod_pg",
        timezone="Asia/Shanghai",
        entities=[
            EntityDef(
                name="sales_order",
                display_name="Sales Order",
                description="Order fact table",
                physical_source=physical_source,
                primary_key="id",
                default_time_dimension="order_date",
                caveats=["Test orders excluded in valid_gmv"],
                rls_policies=[
                    RLSPolicy(
                        name="tenant_scope",
                        column="tenant_id",
                        context_key="tenant_id",
                        operator="eq",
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
                        description="Sales region",
                        allow_live_lookup=True,
                        enum_mapping=region_mapping,
                    ),
                    DimensionDef(
                        name="city",
                        column="city",
                        type="string",
                        description="City name",
                        allow_live_lookup=False,
                        enum_mapping={"SHANGHAI": ["上海", "沪"]},
                    ),
                    DimensionDef(
                        name="secret_margin",
                        column="margin_pct",
                        type="decimal",
                        hidden=True,
                    ),
                ],
                relationships=[
                    RelationshipDef(
                        name="shipping_address",
                        target_entity="address",
                        cardinality="many_to_one",
                        join_on="sales_order.shipping_addr_id = shipping_address.id",
                        description="Shipping destination",
                    ),
                    RelationshipDef(
                        name="billing_address",
                        target_entity="address",
                        cardinality="many_to_one",
                        join_on="sales_order.billing_addr_id = billing_address.id",
                        description="Billing destination",
                    ),
                    RelationshipDef(
                        name="to_customer",
                        target_entity="customer",
                        cardinality="many_to_one",
                        join_on="sales_order.customer_id = to_customer.id",
                        description="Customer dimension",
                    ),
                    RelationshipDef(
                        name="order_lines",
                        target_entity="order_item",
                        cardinality="one_to_many",
                        join_on="sales_order.id = order_lines.order_id",
                        description="Order line items (fanout)",
                    ),
                ],
            ),
            EntityDef(
                name="address",
                primary_key="id",
                dimensions=[
                    DimensionDef(name="province", column="province", type="string"),
                ],
            ),
            EntityDef(
                name="customer",
                primary_key="id",
                dimensions=[
                    DimensionDef(name="industry", column="industry", type="string"),
                ],
                relationships=[
                    RelationshipDef(
                        name="to_country",
                        target_entity="country",
                        cardinality="many_to_one",
                        join_on="customer.country_id = to_country.id",
                        description="Customer country",
                    ),
                ],
            ),
            EntityDef(
                name="country",
                primary_key="id",
                dimensions=[
                    DimensionDef(name="iso_code", column="iso_code", type="string"),
                ],
            ),
            EntityDef(
                name="order_item",
                primary_key="id",
                dimensions=[
                    DimensionDef(name="sku", column="sku", type="string"),
                ],
                relationships=[
                    RelationshipDef(
                        name="to_product",
                        target_entity="product",
                        cardinality="many_to_one",
                        join_on="order_item.product_id = to_product.id",
                    ),
                ],
            ),
            EntityDef(
                name="product",
                primary_key="id",
                dimensions=[
                    DimensionDef(name="category", column="category", type="string"),
                ],
            ),
        ],
        metrics=[
            MetricDef(
                name="raw_gmv",
                display_name="Raw GMV",
                type="atomic",
                entity="sales_order",
                expression="SUM(total_amount)",
                unit="CNY",
                description="Gross merchandise volume",
            ),
            MetricDef(
                name="valid_gmv",
                display_name="Valid GMV",
                type="derived",
                base_metric="raw_gmv",
                filters=["sales_order.region != 'TEST'"],
                unit="CNY",
                description="Valid GMV excluding test region",
            ),
        ],
    )


def _restricted_bundle() -> DomainBundle:
    return DomainBundle(
        version="1.0.0",
        domain="finance",
        display_name="Finance Secret",
        datasource="fin_pg",
        entities=[
            EntityDef(
                name="ledger_entry",
                primary_key="id",
                dimensions=[DimensionDef(name="account", column="account", type="string")],
            )
        ],
        metrics=[
            MetricDef(
                name="net_profit",
                type="atomic",
                entity="ledger_entry",
                expression="SUM(amount)",
            )
        ],
    )


class _InMemorySampleStore:
    def __init__(self, samples: dict[tuple[str, str, str], list[str]] | None = None) -> None:
        self._samples = samples or {}

    async def get_samples(self, *, domain: str, entity: str, dimension: str) -> list[str]:
        return list(self._samples.get((domain, entity, dimension), []))


class _RecordingSQLAdapter:
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        grants: Iterable[str] = ("SELECT",),
        error: Exception | None = None,
    ) -> None:
        self.rows = rows or []
        self.grants = list(grants)
        self.error = error
        self.calls: list[tuple[str, Sequence[Any]]] = []

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        self.calls.append((sql, list(params)))
        if sql.startswith("SET "):
            return []
        if self.error is not None:
            raise self.error
        return list(self.rows)


class _StaticAdapterResolver:
    def __init__(self, adapter: _RecordingSQLAdapter, dialect: DialectName = "postgresql") -> None:
        self._adapter = adapter
        self._dialect = dialect
        self.resolved_datasources: list[str] = []

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[_RecordingSQLAdapter, DialectName, Iterable[str] | None]:
        self.resolved_datasources.append(datasource)
        return self._adapter, self._dialect, self._adapter.grants


# ---------------------------------------------------------------------------
# ModelDetailsService tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_details_overview_filters_restricted_domains_and_bounds_output() -> None:
    many_entities = [
        EntityDef(
            name=f"ent_{i:03d}",
            primary_key="id",
            dimensions=[DimensionDef(name="d", column="d", type="string")],
        )
        for i in range(60)
    ]
    large_bundle = DomainBundle(
        version="1.0.0",
        domain="catalog",
        datasource="prod_pg",
        entities=many_entities,
        metrics=[],
    )
    cache = await _make_cache([_sales_bundle(), _restricted_bundle(), large_bundle])
    service = ModelDetailsService(cache)

    resp = await service.get_details(GetModelDetailsRequest(), _caller("tenant-a"))

    domain_names = [d.domain for d in resp.domains]
    assert "sales" in domain_names
    assert "catalog" in domain_names
    assert "finance" not in domain_names
    assert resp.entities == []
    assert resp.metrics == []

    catalog_summary = next(d for d in resp.domains if d.domain == "catalog")
    assert len(catalog_summary.entities) < 60
    assert len(catalog_summary.entities) > 0


@pytest.mark.asyncio
async def test_model_details_rejects_restricted_and_unknown_domains() -> None:
    cache = await _make_cache([_sales_bundle(), _restricted_bundle()])
    service = ModelDetailsService(cache)

    with pytest.raises(DSLValidationError) as exc_forbidden:
        await service.get_details(GetModelDetailsRequest(domain="finance"), _caller("tenant-a"))
    assert exc_forbidden.value.error.error_code == "TENANT_FORBIDDEN"
    assert exc_forbidden.value.error.http_status == 403
    assert exc_forbidden.value.error.retryable_by_agent is False

    with pytest.raises(DSLValidationError) as exc_unknown:
        await service.get_details(GetModelDetailsRequest(domain="missing"), _caller("tenant-a"))
    assert exc_unknown.value.error.error_code == "UNKNOWN_DOMAIN"
    assert exc_unknown.value.error.http_status == 422
    assert exc_unknown.value.error.retryable_by_agent is True

    # Qualified entity ref targeting a restricted domain without explicit domain still raises 403
    with pytest.raises(DSLValidationError) as exc_qual:
        await service.get_details(
            GetModelDetailsRequest(entity_names=["finance.ledger_entry"]),
            _caller("tenant-a"),
        )
    assert exc_qual.value.error.error_code == "TENANT_FORBIDDEN"


@pytest.mark.asyncio
async def test_model_details_caches_domain_ir_per_version_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = await _make_cache([_sales_bundle()])
    service = ModelDetailsService(cache)

    from semantic_layer.domain.ir import DomainIR

    calls = 0
    orig_from_dict = DomainIR.from_dict

    def counting_from_dict(data: Any) -> DomainIR:
        nonlocal calls
        calls += 1
        return orig_from_dict(data)

    monkeypatch.setattr(DomainIR, "from_dict", classmethod(lambda _cls, d: counting_from_dict(d)))

    await service.get_details(GetModelDetailsRequest(entity_names=["sales_order"]), _caller())
    await service.get_details(GetModelDetailsRequest(metric_names=["valid_gmv"]), _caller())
    assert calls == 1

    # Updating snapshot version_id invalidates the cached DomainIR
    snap = cache.get("sales")
    assert snap is not None
    cache._domains["sales"] = DomainSnapshot(
        domain="sales",
        version_id="00000000-0000-0000-0000-000000000099",
        compiled_ir=snap.compiled_ir,
        tenant_id="tenant-a",
    )
    await service.get_details(GetModelDetailsRequest(entity_names=["sales_order"]), _caller())
    assert calls == 2


@pytest.mark.asyncio
async def test_model_details_returns_full_entity_metric_and_role_qualified_paths_without_secrets() -> None:
    many_enum_bundle = _sales_bundle(virtual_view=True)
    # Add a dimension with > 20 enum entries to test enum_truncated
    big_enum = {f"CODE_{i:02d}": [f"alias_{i}"] for i in range(25)}
    many_enum_bundle.entities[0].dimensions.append(
        DimensionDef(name="channel", column="channel", type="string", enum_mapping=big_enum)
    )
    cache = await _make_cache([many_enum_bundle])
    service = ModelDetailsService(cache, enum_preview_limit=10)

    resp = await service.get_details(
        GetModelDetailsRequest(
            domain="sales",
            entity_names=["sales_order"],
            metric_names=["valid_gmv"],
        ),
        _caller("tenant-a"),
    )

    assert len(resp.entities) == 1
    ent = resp.entities[0]
    assert ent.domain == "sales"
    assert ent.name == "sales_order"
    assert ent.primary_key == "id"
    assert ent.default_time_dimension == "order_date"
    assert ent.caveats == ["Test orders excluded in valid_gmv"]
    assert ent.partition is not None
    assert ent.partition.required is True
    assert ent.partition.column == "dt"
    assert ent.partition.dimension == "order_date"
    assert ent.partition.max_range_days == 90

    dim_names = [d.name for d in ent.dimensions]
    assert "secret_margin" not in dim_names
    assert set(dim_names) == {"order_date", "region", "city", "channel"}

    region_dim = next(d for d in ent.dimensions if d.name == "region")
    assert region_dim.allow_live_lookup is True
    assert region_dim.enum_truncated is False
    assert any(item.value == "EAST_CHINA" and "华东区" in item.aliases for item in region_dim.enum_preview)

    channel_dim = next(d for d in ent.dimensions if d.name == "channel")
    assert channel_dim.enum_truncated is True
    assert len(channel_dim.enum_preview) == 10

    # Role-qualified paths: direct edges + safe 2-hop (to_customer.to_country.*), no __rev_ or fanout 2-hop
    role_prefixes = {rel.role_prefix: rel for rel in ent.relationships}
    assert "shipping_address.*" in role_prefixes
    assert role_prefixes["shipping_address.*"].target_entity == "address"
    assert "billing_address.*" in role_prefixes
    assert role_prefixes["billing_address.*"].target_entity == "address"
    assert "to_customer.*" in role_prefixes
    assert role_prefixes["to_customer.*"].target_entity == "customer"
    assert "to_customer.to_country.*" in role_prefixes
    assert role_prefixes["to_customer.to_country.*"].target_entity == "country"
    assert "order_lines.to_product.*" not in role_prefixes
    assert not any(rel.edge_name.startswith("__rev_") for rel in ent.relationships)

    # Metrics
    assert len(resp.metrics) == 1
    met = resp.metrics[0]
    assert met.name == "valid_gmv"
    assert met.base_metric == "raw_gmv"
    assert met.filters == ["sales_order.region != 'TEST'"]
    assert met.unit == "CNY"

    # Never expose RLS policies, credentials, or virtual_view SQL
    dumped = resp.model_dump_json()
    assert "dwd_sales_order" not in dumped
    assert "tenant_scope" not in dumped
    assert "org_scopes" not in dumped


@pytest.mark.asyncio
async def test_model_details_unknown_entity_and_metric_include_fuzzy_suggestions() -> None:
    cache = await _make_cache([_sales_bundle()])
    service = ModelDetailsService(cache)

    with pytest.raises(DSLValidationError) as exc_ent:
        await service.get_details(
            GetModelDetailsRequest(domain="sales", entity_names=["sales_ordr"]),
            _caller(),
        )
    assert exc_ent.value.error.error_code == "UNKNOWN_ENTITY"
    assert exc_ent.value.error.http_status == 422
    assert "sales_order" in exc_ent.value.error.suggested_fix

    with pytest.raises(DSLValidationError) as exc_met:
        await service.get_details(
            GetModelDetailsRequest(domain="sales", metric_names=["valid_gmv_x"]),
            _caller(),
        )
    assert exc_met.value.error.error_code == "UNKNOWN_METRIC"
    assert exc_met.value.error.http_status == 422
    assert "valid_gmv" in exc_met.value.error.suggested_fix


@pytest.mark.asyncio
async def test_model_details_exposes_effective_exploratory_metadata_only_to_authorized_callers() -> None:
    bundle = _sales_bundle()
    bundle.exploratory_queries = ExploratoryQueryPolicy(
        enabled=True,
        allowed_roles=["explorer"],
        max_aggregations=3,
        max_limit=100,
    )
    sales_order = bundle.entities[0]
    sales_order.exploratory = EntityExploratoryPolicy(enabled=True)
    sales_order.measures[0].allow_exploratory = True
    sales_order.measures.append(
        MeasureDef(
            name="ending_balance",
            column="ending_balance",
            type="decimal",
            allow_exploratory=True,
            non_additive=True,
        )
    )
    sales_order.dimensions[2].sensitivity = "pii"
    cache = await _make_cache([bundle])
    service = ModelDetailsService(cache)

    authorized = _caller(roles=("explorer",)).model_copy(
        update={"can_execute_exploratory_query": True}
    )
    response = await service.get_details(
        GetModelDetailsRequest(domain="sales", entity_names=["sales_order"]), authorized
    )

    assert response.exploratory is not None
    exploratory_domain = response.exploratory.domains[0]
    assert exploratory_domain.limits["max_aggregations"] == 3
    assert exploratory_domain.limits["max_limit"] == 100
    assert exploratory_domain.limits["max_join_depth"] == 8
    entity = exploratory_domain.entities[0]
    assert entity.name == "sales_order"
    assert entity.available is True
    assert [item.name for item in entity.dimensions] == ["order_date", "region"]
    assert entity.dimensions[0].functions == [
        "group_by", "filter", "count_non_null", "count_distinct", "time"
    ]
    assert entity.dimensions[1].functions == [
        "group_by", "filter", "count_non_null", "count_distinct"
    ]
    assert [(item.name, item.functions) for item in entity.measures] == [
        ("total_amount", ["count_non_null", "count_distinct", "sum", "avg", "min", "max"]),
        ("ending_balance", ["count_non_null", "count_distinct", "min", "max"]),
    ]

    unauthorized = _caller(roles=("analyst",)).model_copy(
        update={"can_execute_exploratory_query": True}
    )
    hidden_response = await service.get_details(
        GetModelDetailsRequest(domain="sales", entity_names=["sales_order"]), unauthorized
    )
    assert hidden_response.exploratory is None
    assert "secret_margin" not in response.model_dump_json()
    assert "city" not in response.exploratory.model_dump_json()


# ---------------------------------------------------------------------------
# InMemoryRateLimiter tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_in_memory_rate_limiter_enforces_bucket_and_refills_with_clock() -> None:
    now = 100.0
    limiter = InMemoryRateLimiter(capacity=10, refill_per_sec=10 / 60.0, clock=lambda: now)

    for _ in range(10):
        await limiter.consume("tenant-a:prod_pg:user-1")

    with pytest.raises(RateLimitExceeded) as exc_info:
        await limiter.consume("tenant-a:prod_pg:user-1")
    assert exc_info.value.retry_after_sec == pytest.approx(6.0, rel=1e-3)

    # Independent key still has full quota
    await limiter.consume("tenant-a:prod_pg:user-2")

    # Advancing 6 seconds refills 1 token
    now += 6.0
    await limiter.consume("tenant-a:prod_pg:user-1")

    with pytest.raises(RateLimitExceeded):
        await limiter.consume("tenant-a:prod_pg:user-1")

    # Advancing 60 seconds restores full 10-token bucket
    now += 60.0
    for _ in range(10):
        await limiter.consume("tenant-a:prod_pg:user-1")


# ---------------------------------------------------------------------------
# EnumLookupService tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enum_lookup_rejects_hidden_unknown_and_forbidden() -> None:
    cache = await _make_cache([_sales_bundle(), _restricted_bundle()])
    service = EnumLookupService(ir_cache=cache)

    with pytest.raises(DSLValidationError) as exc_forbidden:
        await service.lookup(
            LookupDimensionValuesRequest(entity="ledger_entry", dimension="account", domain="finance"),
            _caller("tenant-a"),
        )
    assert exc_forbidden.value.error.error_code == "TENANT_FORBIDDEN"
    assert exc_forbidden.value.error.http_status == 403

    with pytest.raises(DSLValidationError) as exc_entity:
        await service.lookup(
            LookupDimensionValuesRequest(entity="unknown_tbl", dimension="region", domain="sales"),
            _caller("tenant-a"),
        )
    assert exc_entity.value.error.error_code == "UNKNOWN_ENTITY"

    with pytest.raises(DSLValidationError) as exc_hidden:
        await service.lookup(
            LookupDimensionValuesRequest(entity="sales_order", dimension="secret_margin", domain="sales"),
            _caller("tenant-a"),
        )
    assert exc_hidden.value.error.error_code == "UNKNOWN_DIMENSION"
    assert "secret_margin" not in exc_hidden.value.error.suggested_fix


@pytest.mark.asyncio
async def test_enum_lookup_tier1_scores_dictionary_and_samples_deterministically() -> None:
    cache = await _make_cache([_sales_bundle()])
    sample_store = _InMemorySampleStore(
        {
            ("sales", "sales_order", "city"): ["成都", "北京", "上海", "成都市高新区"],
            ("sales", "sales_order", "region"): ["EAST_CHINA", "EAST_CENTRAL"],
        }
    )
    adapter = _RecordingSQLAdapter(rows=[{"region_code": "SHOULD_NOT_RUN"}])
    resolver = _StaticAdapterResolver(adapter)
    limiter = InMemoryRateLimiter()

    service = EnumLookupService(
        ir_cache=cache,
        sample_store=sample_store,
        rate_limiter=limiter,
        adapter_resolver=resolver,
    )

    # Disallowed live lookup (city has allow_live_lookup=False) searches dictionary + sample_cache only
    city_resp = await service.lookup(
        LookupDimensionValuesRequest(entity="sales_order", dimension="city", keyword="上海", limit=5),
        _caller(),
    )
    assert city_resp.matches[0].value == "SHANGHAI"
    assert city_resp.matches[0].source == "dictionary"
    assert city_resp.matches[0].confidence == 1.0
    assert "上海" in city_resp.matches[0].aliases
    assert adapter.calls == []

    # Multiple matches on jieba token overlap / prefix never raise AMBIGUOUS_ENUM_ALIAS
    assert isinstance(sample_store, EnumSampleStore)
    assert isinstance(resolver, WarehouseAdapterResolver)
    region_resp = await service.lookup(
        LookupDimensionValuesRequest(
            entity="sales_order",
            dimension="region",
            keyword="华东",
            limit=2,
            domain="sales",
        ),
        _caller(),
    )
    assert len(region_resp.matches) == 2
    assert region_resp.matches[0].value == "EAST_CHINA"
    assert region_resp.matches[0].source == "dictionary"
    assert region_resp.matches[1].value == "EAST_OVERSEAS"
    # limit=2 was already satisfied by Tier 1, so Tier 2 warehouse was NOT queried
    assert adapter.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["postgresql", "mysql", "doris"])
async def test_enum_lookup_tier2_compiles_rls_and_escaped_like_across_dialects(
    dialect: DialectName,
) -> None:
    cache = await _make_cache([_sales_bundle(virtual_view=(dialect == "postgresql"))])
    adapter = _RecordingSQLAdapter(
        rows=[
            {"region_code": "EAST_CHINA"},  # duplicate of Tier 1 -> deduplicated
            {"region_code": "50%_OFF\\VIP"},
            {"region_code": "50%_EXTRA"},
        ]
    )
    resolver = _StaticAdapterResolver(adapter, dialect=dialect)
    limiter = InMemoryRateLimiter()
    service = EnumLookupService(
        ir_cache=cache,
        sample_store=_InMemorySampleStore(),
        rate_limiter=limiter,
        adapter_resolver=resolver,
        query_executor=QueryExecutor(query_timeout_seconds=3.0),
    )

    resp = await service.lookup(
        LookupDimensionValuesRequest(
            entity="sales_order",
            dimension="region",
            keyword="50%_off\\vip",
            limit=5,
            domain="sales",
        ),
        _caller(tenant_id="tenant-a", org_scopes=("org-1", "org-2")),
    )

    assert resolver.resolved_datasources == ["prod_pg"]
    # First call may be SET timeout; find the SELECT DISTINCT call
    select_calls = [call for call in adapter.calls if "SELECT DISTINCT" in call[0]]
    assert len(select_calls) == 1
    sql, params = select_calls[0]

    assert "SELECT DISTINCT" in sql
    assert "LOWER(CAST(" in sql
    assert "LIKE %s ESCAPE" in sql
    assert "LIMIT %s" in sql
    if dialect == "postgresql":
        assert "WITH" in sql
        assert "vv_sales_order" in sql

    # Check bind parameters: RLS tenant_id, RLS org_scopes (2), LIKE pattern, LIMIT
    assert "%50\\%\\_off\\\\vip%" in params
    assert params[-1] == 5
    assert "tenant-a" in params
    assert "org-1" in params
    assert "org-2" in params

    # ASTGuard accepts the generated AST
    ast = sqlglot.parse_one(sql.replace("%s", "?"), read="postgres" if dialect == "postgresql" else dialect)
    assert ASTGuard().validate(ast, dialect=dialect) is ast

    live_values = [m.value for m in resp.matches if m.source == "live"]
    assert "50%_OFF\\VIP" in live_values
    assert "50%_EXTRA" in live_values
    assert len(resp.matches) <= 5


@pytest.mark.asyncio
async def test_enum_lookup_tier2_enforces_rls_rate_limit_timeout_and_sanitized_errors() -> None:
    cache = await _make_cache([_sales_bundle()])
    adapter = _RecordingSQLAdapter(rows=[{"region_code": "WEST"}])
    resolver = _StaticAdapterResolver(adapter, dialect="postgresql")
    limiter = InMemoryRateLimiter(capacity=1, refill_per_sec=1 / 60.0)
    service = EnumLookupService(
        ir_cache=cache,
        rate_limiter=limiter,
        adapter_resolver=resolver,
    )

    # Missing org_scopes claim must fail-closed via RLSInjector (403 RLS_CONTEXT_MISSING)
    with pytest.raises(DSLValidationError) as exc_rls:
        await service.lookup(
            LookupDimensionValuesRequest(entity="sales_order", dimension="region", keyword="west", limit=5),
            _caller(org_scopes=()),
        )
    assert exc_rls.value.error.error_code == "RLS_CONTEXT_MISSING"
    assert exc_rls.value.error.http_status == 403
    assert adapter.calls == []

    # First live call succeeds and consumes the 1 token
    ok_resp = await service.lookup(
        LookupDimensionValuesRequest(entity="sales_order", dimension="region", keyword="west", limit=5),
        _caller(),
    )
    assert [m.value for m in ok_resp.matches] == ["WEST"]

    # Second call hits rate limit -> 429 RATE_LIMITED
    with pytest.raises(DSLValidationError) as exc_rate:
        await service.lookup(
            LookupDimensionValuesRequest(entity="sales_order", dimension="region", keyword="west", limit=5),
            _caller(),
        )
    assert exc_rate.value.error.error_code == "RATE_LIMITED"
    assert exc_rate.value.error.http_status == 429
    assert exc_rate.value.error.retryable_by_agent is True
    assert exc_rate.value.error.details["retry_after_sec"] > 0

    # Timeout maps to 504 QUERY_TIMEOUT
    timeout_adapter = _RecordingSQLAdapter(error=QueryTimeoutError("statement timeout"))
    timeout_service = EnumLookupService(
        ir_cache=cache,
        adapter_resolver=_StaticAdapterResolver(timeout_adapter),
    )
    with pytest.raises(DSLValidationError) as exc_timeout:
        await timeout_service.lookup(
            LookupDimensionValuesRequest(entity="sales_order", dimension="region", keyword="west", limit=5),
            _caller(),
        )
    assert exc_timeout.value.error.error_code == "QUERY_TIMEOUT"
    assert exc_timeout.value.error.http_status == 504

    # Unexpected DB error maps to sanitized 502 WAREHOUSE_EXECUTION_ERROR without leaking DSN/password
    db_err_adapter = _RecordingSQLAdapter(error=RuntimeError("psycopg error password=secret_pw"))
    err_service = EnumLookupService(
        ir_cache=cache,
        adapter_resolver=_StaticAdapterResolver(db_err_adapter),
    )
    with pytest.raises(DSLValidationError) as exc_db:
        await err_service.lookup(
            LookupDimensionValuesRequest(entity="sales_order", dimension="region", keyword="west", limit=5),
            _caller(),
        )
    assert exc_db.value.error.error_code == "WAREHOUSE_EXECUTION_ERROR"
    assert exc_db.value.error.http_status == 502
    assert "secret_pw" not in exc_db.value.error.message
    assert "secret_pw" not in str(exc_db.value.error.details)
