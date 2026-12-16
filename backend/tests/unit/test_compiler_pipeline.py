from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

import pytest
import sqlglot
from sqlglot import exp

from semantic_layer.compiler.dialect import BindContext, DialectName, sqlglot_dialect
from semantic_layer.compiler.pipeline import (
    ASTGuardProtocol,
    CompiledQuery,
    CompilerPipeline,
    OutputColumnSpec,
    PartitionGuardProtocol,
    RLSInjectorProtocol,
)
from semantic_layer.compute import ComputeExecutor
from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    FilterConditionDSL,
    OrderByDSL,
    SemanticQueryDSL,
    TimeDimensionDSL,
)
from semantic_layer.domain.dsl_validator import ValidatedDSL
from semantic_layer.domain.ir import DomainIR, build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle

ALL_DIALECTS: tuple[DialectName, ...] = ("postgresql", "mysql", "doris")


def _build_commerce_ir(
    *,
    virtual_order: bool = False,
    virtual_customer: bool = False,
    allowed_tenants: tuple[str, ...] = (),
    sales_order_rls_policies: tuple[dict[str, Any], ...] = (),
) -> DomainIR:
    customer_source = (
        {
            "virtual_view": (
                "SELECT customer_id, industry, region_id, tenant_id "
                "FROM dim.raw_customer WHERE is_active = 1"
            )
        }
        if virtual_customer
        else {"table": "dwd.dim_customer"}
    )
    order_source = (
        {
            "virtual_view": (
                "SELECT order_id, customer_id, shipping_address_id, billing_address_id, "
                "total_amount, is_test, order_status, region_code, dt, tenant_id "
                "FROM dwd.raw_sales_order WHERE deleted_at IS NULL"
            )
        }
        if virtual_order
        else {"table": "dwd.fact_sales_order"}
    )

    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "commerce",
            "datasource": "prod_pg",
            "timezone": "Asia/Shanghai",
            "allowed_tenants": list(allowed_tenants),
            "entities": [
                {
                    "name": "region",
                    "primary_key": "region_id",
                    "physical_source": {"table": "dwd.dim_region"},
                    "dimensions": [
                        {"name": "region_name", "column": "region_name", "type": "string"},
                    ],
                },
                {
                    "name": "address",
                    "primary_key": "address_id",
                    "physical_source": {"table": "dwd.dim_address"},
                    "dimensions": [
                        {"name": "city", "column": "city", "type": "string"},
                        {"name": "province", "column": "province", "type": "string"},
                    ],
                },
                {
                    "name": "customer",
                    "primary_key": "customer_id",
                    "physical_source": customer_source,
                    "dimensions": [
                        {"name": "industry", "column": "industry", "type": "string"},
                        {"name": "tenant_id", "column": "tenant_id", "type": "string"},
                    ],
                    "relationships": [
                        {
                            "name": "to_region",
                            "target_entity": "region",
                            "cardinality": "many_to_one",
                            "join_on": "customer.region_id = region.region_id",
                        }
                    ],
                },
                {
                    "name": "dim_date",
                    "primary_key": "calendar_date",
                    "physical_source": {"table": "dwd.dim_date"},
                    "dimensions": [
                        {"name": "calendar_date", "column": "calendar_date", "type": "date"},
                    ],
                },
                {
                    "name": "sales_order",
                    "primary_key": "order_id",
                    "physical_source": order_source,
                    "rls_policies": list(sales_order_rls_policies),
                    "measures": [
                        {"name": "total_amount", "column": "total_amount", "type": "decimal"},
                    ],
                    "dimensions": [
                        {"name": "customer_id", "column": "customer_id", "type": "integer"},
                        {"name": "is_test", "column": "is_test", "type": "integer"},
                        {"name": "order_status", "column": "order_status", "type": "integer"},
                        {
                            "name": "region",
                            "column": "region_code",
                            "type": "string",
                            "enum_mapping": {
                                "EAST_CHINA": ["华东", "华东区"],
                                "NORTH_CHINA": ["华北", "华北区"],
                            },
                        },
                        {"name": "dt", "column": "dt", "type": "date"},
                        {"name": "tenant_id", "column": "tenant_id", "type": "string"},
                    ],
                    "relationships": [
                        {
                            "name": "to_customer",
                            "target_entity": "customer",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.customer_id = customer.customer_id",
                        },
                        {
                            "name": "to_date",
                            "target_entity": "dim_date",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.dt = dim_date.calendar_date",
                        },
                        {
                            "name": "shipping_address",
                            "target_entity": "address",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.shipping_address_id = address.address_id",
                            "is_default": True,
                        },
                        {
                            "name": "billing_address",
                            "target_entity": "address",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.billing_address_id = address.address_id",
                        },
                    ],
                },
                {
                    "name": "refund",
                    "primary_key": "refund_id",
                    "physical_source": {"table": "dwd.fact_refund"},
                    "measures": [
                        {"name": "refund_amt", "column": "refund_amt", "type": "decimal"},
                    ],
                    "dimensions": [
                        {"name": "refund_dt", "column": "refund_dt", "type": "date"},
                        {"name": "tenant_id", "column": "tenant_id", "type": "string"},
                    ],
                    "relationships": [
                        {
                            "name": "to_customer",
                            "target_entity": "customer",
                            "cardinality": "many_to_one",
                            "join_on": "refund.customer_id = customer.customer_id",
                        },
                        {
                            "name": "to_date",
                            "target_entity": "dim_date",
                            "cardinality": "many_to_one",
                            "join_on": "refund.refund_dt = dim_date.calendar_date",
                        },
                    ],
                },
                {
                    "name": "sales_quota",
                    "primary_key": "quota_id",
                    "physical_source": {"table": "dwd.fact_sales_quota"},
                    "measures": [
                        {"name": "quota_amt", "column": "quota_amt", "type": "decimal"},
                    ],
                    "dimensions": [
                        {"name": "quota_month", "column": "quota_month", "type": "date"},
                    ],
                    "relationships": [
                        {
                            "name": "to_region",
                            "target_entity": "region",
                            "cardinality": "many_to_one",
                            "join_on": "sales_quota.region_id = region.region_id",
                        }
                    ],
                },
            ],
            "metrics": [
                {
                    "name": "valid_gmv",
                    "type": "derived",
                    "entity": "sales_order",
                    "base_expression": "SUM(total_amount)",
                    "filters": ["is_test = 0", "order_status IN (2, 3, 4)"],
                },
                {
                    "name": "paying_customers",
                    "type": "derived",
                    "entity": "sales_order",
                    "base_expression": "COUNT_DISTINCT(customer_id)",
                    "filters": ["is_test = 0", "order_status IN (2, 3, 4)"],
                },
                {
                    "name": "aov",
                    "type": "composite",
                    "expression": "valid_gmv / paying_customers",
                },
                {
                    "name": "refund_amount",
                    "type": "atomic",
                    "entity": "refund",
                    "expression": "SUM(refund_amt)",
                },
                {
                    "name": "net_gmv",
                    "type": "composite",
                    "expression": "valid_gmv - COALESCE(refund_amount, 0)",
                },
                {
                    "name": "quota",
                    "type": "atomic",
                    "entity": "sales_quota",
                    "expression": "SUM(quota_amt)",
                },
                {
                    "name": "quota_attainment",
                    "type": "composite",
                    "expression": "valid_gmv / quota",
                },
            ],
        }
    )
    return build_domain_ir(bundle)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_standard_single_grain_prd_query_across_dialects(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        dimensions=["to_customer.industry", "sales_order.region"],
        time_dimension=TimeDimensionDSL(
            name="sales_order.dt",
            granularity="month",
            date_range=["2026-01-01", "2026-11-30"],
        ),
        filters=[
            FilterConditionDSL(
                field="sales_order.region",
                operator="eq",
                value="华东区",
            )
        ],
        order_by=[OrderByDSL(field="valid_gmv", direction="desc")],
        limit=50,
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    assert isinstance(result, CompiledQuery)
    assert result.dialect == dialect
    assert result.datasource == "prod_pg"
    assert result.effective_limit == 50
    assert result.bind_params == ["EAST_CHINA"]
    assert "LIMIT 51" in result.sql
    assert "GROUP BY 1" not in result.sql
    assert "2026-01-01" in result.sql
    assert "2026-12-01" in result.sql
    assert "unioned_grains" not in result.sql

    if dialect == "postgresql":
        assert "DATE_TRUNC('MONTH'" in result.sql
        assert '"to_customer.industry"' in result.sql
        assert '"sales_order.region"' in result.sql
        assert '"sales_order.dt"' in result.sql
    elif dialect == "mysql":
        assert "DATE_FORMAT(" in result.sql
        assert "`to_customer.industry`" in result.sql
        assert "`sales_order.region`" in result.sql
        assert "`sales_order.dt`" in result.sql
    else:
        assert "DATE_TRUNC(" in result.sql
        assert "`to_customer.industry`" in result.sql
        assert "`sales_order.region`" in result.sql
        assert "`sales_order.dt`" in result.sql

    assert result.columns == [
        OutputColumnSpec(name="to_customer.industry", type="string", role="dimension"),
        OutputColumnSpec(name="sales_order.region", type="string", role="dimension"),
        OutputColumnSpec(name="sales_order.dt", type="date", role="time_dimension"),
        OutputColumnSpec(name="valid_gmv", type="decimal", role="metric", non_additive=False),
    ]
    assert "EAST_CHINA" in " ".join(result.applied_filters)
    assert "valid_gmv" in result.metric_definitions

    parsed = sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect))
    assert isinstance(parsed, exp.Select)
    assert "EAST_CHINA" in result.lineage_sql


@pytest.mark.parametrize(
    ("operator", "value", "expected_sql"),
    [
        ("like", "EAST%", "LIKE %s"),
        ("lte", 100, "<= %s"),
    ],
)
def test_default_pipeline_accepts_like_and_lte_filters(
    operator: str,
    value: Any,
    expected_sql: str,
) -> None:
    result = CompilerPipeline().compile(
        SemanticQueryDSL(
            metrics=["valid_gmv"],
            filters=[
                FilterConditionDSL(
                    field="sales_order.region" if operator == "like" else "sales_order.order_status",
                    operator=operator,
                    value=value,
                )
            ],
        ),
        _build_commerce_ir(),
    )

    assert expected_sql in result.sql
    assert result.bind_params == [value]


def test_bare_pipeline_runs_default_ast_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[exp.Expression, DialectName]] = []

    class RecordingASTGuard:
        def validate(self, ast: exp.Expression, *, dialect: DialectName) -> exp.Expression:
            calls.append((ast, dialect))
            return ast

    import semantic_layer.compiler.pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module, "ASTGuard", RecordingASTGuard)
    pipeline = CompilerPipeline()
    pipeline.compile(SemanticQueryDSL(metrics=["valid_gmv"]), _build_commerce_ir())

    assert len(calls) == 1
    assert isinstance(calls[0][0], exp.Select)
    assert calls[0][1] == "postgresql"


def test_bare_pipeline_enforces_default_rls_injector() -> None:
    domain_ir = _build_commerce_ir(
        allowed_tenants=("T1",),
        sales_order_rls_policies=(
            {"name": "tenant", "column": "tenant_id", "context_key": "tenant_id"},
        ),
    )
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(metrics=["valid_gmv"])

    with pytest.raises(DSLValidationError) as missing_context:
        pipeline.compile(dsl, domain_ir)
    assert missing_context.value.error.error_code == "RLS_CONTEXT_MISSING"

    result = pipeline.compile(dsl, domain_ir, caller_context={"tenant_id": "T1"})

    assert result.bind_params == ["T1"]
    assert '"t_sales_order"."tenant_id" = %s' in result.sql


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_role_playing_dimensions_produce_distinct_aliases(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        dimensions=["shipping_address.city", "billing_address.city"],
        filters=[
            FilterConditionDSL(
                field="shipping_address.city",
                operator="eq",
                value="Shanghai",
            )
        ],
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    assert "t_shipping_address" in result.sql
    assert "t_billing_address" in result.sql
    assert result.bind_params == ["Shanghai"]
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_multi_grain_query_emits_ctes_union_all_and_outer_group_by(
    dialect: DialectName,
) -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv", "refund_amount", "net_gmv"],
        dimensions=["customer.industry"],
        time_dimension=TimeDimensionDSL(
            name="dim_date.calendar_date",
            granularity="month",
            date_range=["2026-01-01", "2026-11-30"],
        ),
        limit=50,
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    assert "cte_sales_order" in result.sql
    assert "cte_refund" in result.sql
    assert "unioned_grains" in result.sql
    assert "UNION ALL" in result.sql
    assert "MAX(" in result.sql
    assert "LIMIT 51" in result.sql
    if dialect == "postgresql":
        assert 'GROUP BY "dim_0", "dim_1"' in result.sql
    else:
        assert "GROUP BY `dim_0`, `dim_1`" in result.sql
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


def test_unshared_dimension_reject_and_unscoped_filter_errors() -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()

    # Default unshared_dimension_mode="reject" rejects unshared dimension
    dsl_unshared_dim = SemanticQueryDSL(
        metrics=["valid_gmv", "refund_amount"],
        dimensions=["sales_order.region"],
    )
    with pytest.raises(DSLValidationError) as exc_info:
        pipeline.compile(dsl_unshared_dim, domain_ir)
    assert exc_info.value.error.error_code == "INCOMPATIBLE_DIMENSION_GRAIN"
    assert exc_info.value.error.details["dimension"] == "sales_order.region"
    assert exc_info.value.error.details["missing_from_entity"] == "refund"

    # Unshared filter without scope_entity raises UNSCOPED_UNSHARED_FILTER even with null_pad
    dsl_unscoped_flt = SemanticQueryDSL(
        metrics=["valid_gmv", "refund_amount"],
        dimensions=["customer.industry"],
        filters=[FilterConditionDSL(field="sales_order.region", operator="eq", value="华东区")],
        unshared_dimension_mode="null_pad",
    )
    with pytest.raises(DSLValidationError) as exc_flt:
        pipeline.compile(dsl_unscoped_flt, domain_ir)
    assert exc_flt.value.error.error_code == "UNSCOPED_UNSHARED_FILTER"


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_unshared_dimension_null_pad_and_scoped_filter(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv", "refund_amount"],
        dimensions=["customer.industry", "sales_order.region"],
        filters=[
            FilterConditionDSL(
                field="sales_order.region",
                operator="eq",
                value="华东区",
                scope_entity="sales_order",
            )
        ],
        unshared_dimension_mode="null_pad",
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    assert result.bind_params == ["EAST_CHINA"]
    assert "cte_sales_order" in result.sql
    assert "cte_refund" in result.sql
    assert "UNION ALL" in result.sql
    assert "CAST(NULL AS" in result.sql
    assert result.sql.count("%s") == 1
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_broadcast_mode_marks_non_additive_metrics(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv", "quota", "quota_attainment"],
        dimensions=["region.region_name", "customer.industry"],
        unshared_dimension_mode="broadcast",
        limit=25,
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    assert "cte_sales_order" in result.sql
    assert "cte_sales_quota" in result.sql
    assert "LEFT JOIN" in result.sql
    assert "LIMIT 26" in result.sql
    if dialect == "postgresql":
        assert "IS NOT DISTINCT FROM" in result.sql
    else:
        assert "<=>" in result.sql

    assert result.non_additive_metrics == {"quota", "quota_attainment"}
    cols_by_name = {col.name: col for col in result.columns}
    assert cols_by_name["valid_gmv"].non_additive is False
    assert cols_by_name["quota"].non_additive is True
    assert cols_by_name["quota_attainment"].non_additive is True
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_composite_nullif_and_having_filters_emit_final_metrics_cte(
    dialect: DialectName,
) -> None:
    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv", "aov"],
        dimensions=["customer.industry"],
        filters=[FilterConditionDSL(field="aov", operator="gt", value=100)],
        order_by=[OrderByDSL(field="aov", direction="desc")],
        limit=30,
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    assert "NULLIF(" in result.sql
    assert "final_metrics" in result.sql
    assert "SELECT * FROM" in result.sql
    assert "LIMIT 31" in result.sql
    assert result.bind_params == [100]
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_virtual_view_and_zero_dimension_total_query(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir(virtual_order=True)
    pipeline = CompilerPipeline()
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        dimensions=[],
        time_dimension=TimeDimensionDSL(
            name="sales_order.dt",
            granularity="none",
            date_range=["2026-01-01", "2026-03-31"],
        ),
        limit=10,
    )

    result = pipeline.compile(dsl, domain_ir, dialect=dialect)

    q_vv = '"vv_sales_order"' if dialect == "postgresql" else "`vv_sales_order`"
    assert result.sql.count(f"{q_vv} AS (") == 1
    assert f"FROM {q_vv} AS" in result.sql
    assert "GROUP BY" not in result.sql
    assert "LIMIT 11" in result.sql
    assert result.columns == [
        OutputColumnSpec(name="valid_gmv", type="decimal", role="metric", non_additive=False)
    ]
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.asyncio
async def test_hooks_invoked_in_stage_order_and_compute_executor_runs_off_thread() -> None:
    call_order: list[str] = []

    class MockPartitionGuard:
        def enforce(
            self,
            *,
            grain_plans: Sequence[Any],
            validated_dsl: ValidatedDSL,
            domain_ir: DomainIR,
            dialect: DialectName,
            caller_context: Any | None = None,
        ) -> None:
            call_order.append("partition_guard")
            assert caller_context == {"tenant_id": "t_1"}
            assert isinstance(validated_dsl, ValidatedDSL)
            assert dialect == "postgresql"
            for grain in grain_plans:
                grain.where_predicates.append(
                    exp.GTE(
                        this=exp.column("dt", table=grain.join_plan.root_alias),
                        expression=exp.Literal.string("2026-01-01"),
                    )
                )

    class MockRLSInjector:
        def inject(
            self,
            *,
            grain_plans: Sequence[Any],
            domain_ir: DomainIR,
            bind_ctx: BindContext,
            caller_context: Any | None = None,
            audit_metadata: list[dict[str, str]] | None = None,
        ) -> None:
            call_order.append("rls_injector")
            assert caller_context == {"tenant_id": "t_1"}
            if audit_metadata is not None:
                audit_metadata.append({"entity": "sales_order", "policy": "tenant", "action": "bypassed"})
            for grain in grain_plans:
                tenant_param = bind_ctx.add_param(caller_context["tenant_id"])
                grain.where_predicates.append(
                    exp.EQ(
                        this=exp.column("tenant_id", table=grain.join_plan.root_alias),
                        expression=tenant_param,
                    )
                )
                for node in grain.join_plan.joins:
                    if "tenant_id" in node.entity.dimensions:
                        join_param = bind_ctx.add_param(caller_context["tenant_id"])
                        grain.join_rls_predicates.setdefault(node.alias, []).append(
                            exp.EQ(
                                this=exp.column("tenant_id", table=node.alias),
                                expression=join_param,
                            )
                        )

    class MockASTGuard:
        def validate(
            self,
            ast: exp.Expression,
            *,
            dialect: DialectName,
        ) -> exp.Expression:
            call_order.append("ast_guard")
            assert isinstance(ast, exp.Select)
            assert dialect == "postgresql"
            return ast

    pg = MockPartitionGuard()
    rls = MockRLSInjector()
    ag = MockASTGuard()
    assert isinstance(pg, PartitionGuardProtocol)
    assert isinstance(rls, RLSInjectorProtocol)
    assert isinstance(ag, ASTGuardProtocol)

    domain_ir = _build_commerce_ir()
    pipeline = CompilerPipeline(
        rls_injector=rls,
        partition_guard=pg,
        ast_guard=ag,
    )
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        dimensions=["to_customer.industry"],
        filters=[FilterConditionDSL(field="sales_order.region", operator="eq", value="华东区")],
    )

    caller = {"tenant_id": "t_1"}
    main_tid = threading.get_ident()
    compiled_tid: list[int] = []

    def _compile_on_worker() -> CompiledQuery:
        compiled_tid.append(threading.get_ident())
        return pipeline.compile(
            dsl,
            domain_ir,
            dialect="postgresql",
            caller_context=caller,
        )

    executor = ComputeExecutor(max_workers=2)
    result = await executor.run(_compile_on_worker)

    assert len(compiled_tid) == 1
    assert compiled_tid[0] != main_tid
    assert call_order == ["partition_guard", "rls_injector", "ast_guard"]
    assert result.bind_params == ["t_1", "EAST_CHINA", "t_1"]
    assert result.audit_metadata == [{"entity": "sales_order", "policy": "tenant", "action": "bypassed"}]
    assert '"t_sales_order"."dt" >= \'2026-01-01\'' in result.sql
    assert '"t_to_customer"."tenant_id" = %s' in result.sql
    assert '"t_sales_order"."tenant_id" = %s' in result.sql
    assert result.sql.index('"t_sales_order"."tenant_id" = %s') > result.sql.index("WHERE")
    assert result.sql.index('"t_to_customer"."tenant_id" = %s') > result.sql.index(" ON ")
    assert "t_1" not in result.sql
    assert "华东区" not in result.sql
    assert isinstance(sqlglot.parse_one(result.lineage_sql, read="postgres"), exp.Select)
