from __future__ import annotations

import pytest
import sqlglot
from sqlglot import exp

from semantic_layer.compiler.cte_builder import (
    CTEBuilder,
    CTEBuildResult,
    GrainSubPlan,
    ProjectedDimensionSpec,
)
from semantic_layer.compiler.dialect import (
    BindContext,
    DialectName,
    render_query,
    sqlglot_dialect,
)
from semantic_layer.compiler.expr_compiler import ExprCompiler
from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.compiler.time_compiler import build_time_bucket_expr
from semantic_layer.domain.dsl_schema import OrderByDSL
from semantic_layer.domain.ir import DomainIR, build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle

ALL_DIALECTS: tuple[DialectName, ...] = ("postgresql", "mysql", "doris")


def _build_commerce_ir(
    *,
    virtual_root: bool = False,
    virtual_customer: bool = False,
) -> DomainIR:
    customer_source = (
        {"virtual_view": "SELECT customer_id, industry, region_id, tenant_id FROM dim.raw_customer WHERE is_active = 1"}
        if virtual_customer
        else {"table": "dwd.dim_customer"}
    )
    order_source = (
        {"virtual_view": "SELECT order_id, customer_id, total_amount, is_test, order_status, dt, tenant_id FROM dwd.raw_sales_order WHERE deleted_at IS NULL"}
        if virtual_root
        else {"table": "dwd.fact_sales_order"}
    )

    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "commerce",
            "datasource": "prod_pg",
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
                    "measures": [
                        {"name": "total_amount", "column": "total_amount", "type": "decimal"},
                    ],
                    "dimensions": [
                        {"name": "customer_id", "column": "customer_id", "type": "integer"},
                        {"name": "is_test", "column": "is_test", "type": "integer"},
                        {"name": "order_status", "column": "order_status", "type": "integer"},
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
def test_single_grain_emits_explicit_group_by_and_limit_plus_one(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv", "aov"], domain_ir)
    group = metric_plan.grain_groups["sales_order"]
    join_plan = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", "dim_date.calendar_date", *group.filter_field_refs],
        None,
        domain_ir,
    )

    bind_ctx = BindContext()
    p_dt_start = bind_ctx.add_param("2026-01-01")
    p_dt_end = bind_ctx.add_param("2026-12-01")

    dims = [
        ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string"),
        ProjectedDimensionSpec(alias="dim_1", output_name="dim_date.calendar_date", data_type="date"),
    ]
    time_expr = build_time_bucket_expr(
        exp.column("calendar_date", table=join_plan.alias_for("dim_date.calendar_date")),
        granularity="month",
        physical_format="date",
        dialect=dialect,
    )
    sub_plan = GrainSubPlan(
        entity_key="sales_order",
        join_plan=join_plan,
        leaf_metrics=group.leaf_metrics,
        dim_expressions={
            "dim_0": exp.column("industry", table=join_plan.alias_for("customer.industry")),
            "dim_1": time_expr,
        },
        where_predicates=[
            exp.GTE(this=exp.column("dt", table=join_plan.root_alias), expression=p_dt_start),
            exp.LT(this=exp.column("dt", table=join_plan.root_alias), expression=p_dt_end),
        ],
    )

    result = CTEBuilder.build(
        grain_plans=[sub_plan],
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        order_by=[OrderByDSL(field="valid_gmv", direction="desc")],
        limit=50,
    )
    assert isinstance(result, CTEBuildResult)

    sql, params, lineage_sql = render_query(result.ast, bind_ctx, dialect)
    assert params == ["2026-01-01", "2026-12-01"]
    assert "unioned_grains" not in sql
    assert "cte_sales_order" not in sql
    assert "LIMIT 51" in sql
    assert "GROUP BY 1" not in sql
    assert "NULLIF(" in sql

    if dialect == "postgresql":
        assert '"customer.industry"' in sql
        assert '"dim_date.calendar_date"' in sql
        assert 'GROUP BY "t_to_customer"."industry", CAST(DATE_TRUNC(' in sql
    else:
        assert "`customer.industry`" in sql
        assert "`dim_date.calendar_date`" in sql
        assert "GROUP BY `t_to_customer`.`industry`" in sql

    parsed = sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect))
    assert isinstance(parsed, exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_virtual_view_emits_vv_cte_once_at_top_of_with(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir(virtual_root=True, virtual_customer=True)
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv", "refund_amount"], domain_ir)

    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )
    refund_join = JoinPathPlanner.plan_for_grain(
        "refund",
        ["customer.industry", *metric_plan.grain_groups["refund"].filter_field_refs],
        None,
        domain_ir,
    )

    dims = [ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string")]
    plans = [
        GrainSubPlan(
            entity_key="sales_order",
            join_plan=order_join,
            leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
            dim_expressions={"dim_0": exp.column("industry", table=order_join.alias_for("customer.industry"))},
        ),
        GrainSubPlan(
            entity_key="refund",
            join_plan=refund_join,
            leaf_metrics=metric_plan.grain_groups["refund"].leaf_metrics,
            dim_expressions={"dim_0": exp.column("industry", table=refund_join.alias_for("customer.industry"))},
        ),
    ]

    result = CTEBuilder.build(
        grain_plans=plans,
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=100,
    )
    sql, params, lineage_sql = render_query(result.ast, BindContext(), dialect)
    assert params == []

    # Both vv_sales_order and vv_customer emitted once before grain CTEs
    q_vv_order = '"vv_sales_order"' if dialect == "postgresql" else "`vv_sales_order`"
    q_vv_cust = '"vv_customer"' if dialect == "postgresql" else "`vv_customer`"
    assert sql.count(f"{q_vv_order} AS (") == 1
    assert sql.count(f"{q_vv_cust} AS (") == 1
    assert sql.index(q_vv_order) < sql.index("cte_sales_order")
    assert sql.index(q_vv_cust) < sql.index("cte_sales_order")
    assert "vv_sales_order" in sql and "t_sales_order" in sql
    assert "vv_customer" in sql and "t_to_customer" in sql
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_virtual_view_single_grain_root_emits_vv_cte_and_scans_it(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir(virtual_root=True)
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv"], domain_ir)
    join_plan = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )
    sub_plan = GrainSubPlan(
        entity_key="sales_order",
        join_plan=join_plan,
        leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
        dim_expressions={"dim_0": exp.column("industry", table=join_plan.alias_for("customer.industry"))},
    )
    result = CTEBuilder.build(
        grain_plans=[sub_plan],
        dimensions=[ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string")],
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=10,
    )
    sql, _, lineage_sql = render_query(result.ast, BindContext(), dialect)
    q_vv_order = '"vv_sales_order"' if dialect == "postgresql" else "`vv_sales_order`"
    assert sql.count(f"{q_vv_order} AS (") == 1
    assert f"FROM {q_vv_order} AS" in sql
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_multi_grain_null_pad_and_count_distinct_typed_null(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["paying_customers", "refund_amount"], domain_ir)

    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )
    refund_join = JoinPathPlanner.plan_for_grain(
        "refund",
        [],
        None,
        domain_ir,
    )

    dims = [ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string")]
    plans = [
        GrainSubPlan(
            entity_key="sales_order",
            join_plan=order_join,
            leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
            dim_expressions={"dim_0": exp.column("industry", table=order_join.alias_for("customer.industry"))},
        ),
        GrainSubPlan(
            entity_key="refund",
            join_plan=refund_join,
            leaf_metrics=metric_plan.grain_groups["refund"].leaf_metrics,
            dim_expressions={"dim_0": None},
        ),
    ]

    result = CTEBuilder.build(
        grain_plans=plans,
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=20,
    )
    sql, _, lineage_sql = render_query(result.ast, BindContext(), dialect)
    if dialect == "postgresql":
        assert "CAST(NULL AS TEXT)" in sql
        assert "CAST(NULL AS BIGINT)" in sql
        assert "CAST(NULL AS NUMERIC)" in sql
    elif dialect == "mysql":
        assert "CAST(NULL AS CHAR)" in sql
        assert "CAST(NULL AS SIGNED)" in sql
        assert "CAST(NULL AS DECIMAL(18, 4))" in sql
    else:
        assert "CAST(NULL AS VARCHAR)" in sql
        assert "CAST(NULL AS BIGINT)" in sql
        assert "CAST(NULL AS DECIMAL(18, 4))" in sql
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_single_finer_broadcast_left_joins_directly_without_union(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv", "quota"], domain_ir)
    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        [
            "to_customer.to_region.region_name",
            "customer.industry",
            *metric_plan.grain_groups["sales_order"].filter_field_refs,
        ],
        None,
        domain_ir,
    )
    quota_join = JoinPathPlanner.plan_for_grain("sales_quota", ["region.region_name"], None, domain_ir)
    dims = [
        ProjectedDimensionSpec(alias="dim_0", output_name="region.region_name", data_type="string"),
        ProjectedDimensionSpec(alias="dim_1", output_name="customer.industry", data_type="string"),
    ]
    plans = [
        GrainSubPlan(
            entity_key="sales_order",
            join_plan=order_join,
            leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column("region_name", table=order_join.alias_for("to_customer.to_region.region_name")),
                "dim_1": exp.column("industry", table=order_join.alias_for("customer.industry")),
            },
        ),
        GrainSubPlan(
            entity_key="sales_quota",
            join_plan=quota_join,
            leaf_metrics=metric_plan.grain_groups["sales_quota"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column("region_name", table=quota_join.alias_for("region.region_name")),
                "dim_1": None,
            },
            is_broadcast_coarse=True,
        ),
    ]
    result = CTEBuilder.build(
        grain_plans=plans,
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=15,
    )
    sql, _, lineage_sql = render_query(result.ast, BindContext(), dialect)
    assert "unioned_grains" not in sql
    assert "cte_sales_order" in sql
    assert "cte_sales_quota" in sql
    assert "LEFT JOIN" in sql
    assert "quota" in result.non_additive_metrics
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_single_grain_having_filters_wraps_in_final_metrics(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv", "aov"], domain_ir)
    join_plan = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )
    bind_ctx = BindContext()
    p_having = bind_ctx.add_param(500)
    sub_plan = GrainSubPlan(
        entity_key="sales_order",
        join_plan=join_plan,
        leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
        dim_expressions={"dim_0": exp.column("industry", table=join_plan.alias_for("customer.industry"))},
    )
    result = CTEBuilder.build(
        grain_plans=[sub_plan],
        dimensions=[ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string")],
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        having_predicates=[exp.GT(this=exp.column("aov"), expression=p_having)],
        limit=30,
    )
    sql, params, lineage_sql = render_query(result.ast, bind_ctx, dialect)
    assert "final_metrics" in sql
    assert "SELECT * FROM" in sql
    assert "LIMIT 31" in sql
    assert params == [500]
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_multi_grain_union_all_and_outer_group_by_across_dialects(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv", "refund_amount", "net_gmv"], domain_ir)

    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", "dim_date.calendar_date", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )
    refund_join = JoinPathPlanner.plan_for_grain(
        "refund",
        ["customer.industry", "dim_date.calendar_date", *metric_plan.grain_groups["refund"].filter_field_refs],
        None,
        domain_ir,
    )

    dims = [
        ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string"),
        ProjectedDimensionSpec(alias="dim_1", output_name="dim_date.calendar_date", data_type="date"),
    ]
    plans = [
        GrainSubPlan(
            entity_key="sales_order",
            join_plan=order_join,
            leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column("industry", table=order_join.alias_for("customer.industry")),
                "dim_1": build_time_bucket_expr(
                    exp.column("calendar_date", table=order_join.alias_for("dim_date.calendar_date")),
                    granularity="month",
                    physical_format="date",
                    dialect=dialect,
                ),
            },
        ),
        GrainSubPlan(
            entity_key="refund",
            join_plan=refund_join,
            leaf_metrics=metric_plan.grain_groups["refund"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column("industry", table=refund_join.alias_for("customer.industry")),
                "dim_1": build_time_bucket_expr(
                    exp.column("calendar_date", table=refund_join.alias_for("dim_date.calendar_date")),
                    granularity="month",
                    physical_format="date",
                    dialect=dialect,
                ),
            },
        ),
    ]

    result = CTEBuilder.build(
        grain_plans=plans,
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=50,
    )
    sql, _, lineage_sql = render_query(result.ast, BindContext(), dialect)

    assert "cte_sales_order" in sql
    assert "cte_refund" in sql
    assert "unioned_grains" in sql
    assert "UNION ALL" in sql
    assert "MAX(" in sql
    assert "LIMIT 51" in sql

    if dialect == "postgresql":
        assert "CAST(NULL AS NUMERIC)" in sql
        assert 'GROUP BY "dim_0", "dim_1"' in sql
    else:
        assert "CAST(NULL AS DECIMAL(18, 4))" in sql
        assert "GROUP BY `dim_0`, `dim_1`" in sql

    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_zero_dimension_queries_omit_group_by_single_and_multi_grain(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()

    # Single-grain zero-dimension total
    sg_plan = ExprCompiler.compile_metrics(["valid_gmv"], domain_ir)
    sg_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        sg_plan.grain_groups["sales_order"].filter_field_refs,
        None,
        domain_ir,
    )
    sg_res = CTEBuilder.build(
        grain_plans=[
            GrainSubPlan(
                entity_key="sales_order",
                join_plan=sg_join,
                leaf_metrics=sg_plan.grain_groups["sales_order"].leaf_metrics,
            )
        ],
        dimensions=[],
        metric_plan=sg_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=10,
    )
    sg_sql, _, sg_lineage = render_query(sg_res.ast, BindContext(), dialect)
    assert "GROUP BY" not in sg_sql
    assert "LIMIT 11" in sg_sql
    assert isinstance(sqlglot.parse_one(sg_lineage, read=sqlglot_dialect(dialect)), exp.Select)

    # Multi-grain zero-dimension total
    mg_plan = ExprCompiler.compile_metrics(["valid_gmv", "refund_amount"], domain_ir)
    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        mg_plan.grain_groups["sales_order"].filter_field_refs,
        None,
        domain_ir,
    )
    refund_join = JoinPathPlanner.plan_for_grain(
        "refund",
        mg_plan.grain_groups["refund"].filter_field_refs,
        None,
        domain_ir,
    )
    mg_res = CTEBuilder.build(
        grain_plans=[
            GrainSubPlan(
                entity_key="sales_order",
                join_plan=order_join,
                leaf_metrics=mg_plan.grain_groups["sales_order"].leaf_metrics,
            ),
            GrainSubPlan(
                entity_key="refund",
                join_plan=refund_join,
                leaf_metrics=mg_plan.grain_groups["refund"].leaf_metrics,
            ),
        ],
        dimensions=[],
        metric_plan=mg_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=10,
    )
    mg_sql, _, mg_lineage = render_query(mg_res.ast, BindContext(), dialect)
    assert "GROUP BY" not in mg_sql
    assert "UNION ALL" in mg_sql
    assert "MAX(" in mg_sql
    assert "LIMIT 11" in mg_sql
    assert isinstance(sqlglot.parse_one(mg_lineage, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_broadcast_mode_merges_finer_grains_and_left_joins_coarser_with_null_safe_eq(
    dialect: DialectName,
) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(
        ["valid_gmv", "refund_amount", "quota", "quota_attainment"],
        domain_ir,
    )

    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        [
            "to_customer.to_region.region_name",
            "customer.industry",
            *metric_plan.grain_groups["sales_order"].filter_field_refs,
        ],
        None,
        domain_ir,
    )
    refund_join = JoinPathPlanner.plan_for_grain(
        "refund",
        [
            "to_customer.to_region.region_name",
            "customer.industry",
            *metric_plan.grain_groups["refund"].filter_field_refs,
        ],
        None,
        domain_ir,
    )
    quota_join = JoinPathPlanner.plan_for_grain(
        "sales_quota",
        ["region.region_name"],
        None,
        domain_ir,
    )

    dims = [
        ProjectedDimensionSpec(alias="dim_0", output_name="region.region_name", data_type="string"),
        ProjectedDimensionSpec(alias="dim_1", output_name="customer.industry", data_type="string"),
    ]
    plans = [
        GrainSubPlan(
            entity_key="sales_order",
            join_plan=order_join,
            leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column(
                    "region_name",
                    table=order_join.alias_for("to_customer.to_region.region_name"),
                ),
                "dim_1": exp.column("industry", table=order_join.alias_for("customer.industry")),
            },
        ),
        GrainSubPlan(
            entity_key="refund",
            join_plan=refund_join,
            leaf_metrics=metric_plan.grain_groups["refund"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column(
                    "region_name",
                    table=refund_join.alias_for("to_customer.to_region.region_name"),
                ),
                "dim_1": exp.column("industry", table=refund_join.alias_for("customer.industry")),
            },
        ),
        GrainSubPlan(
            entity_key="sales_quota",
            join_plan=quota_join,
            leaf_metrics=metric_plan.grain_groups["sales_quota"].leaf_metrics,
            dim_expressions={
                "dim_0": exp.column("region_name", table=quota_join.alias_for("region.region_name")),
                "dim_1": None,
            },
            is_broadcast_coarse=True,
        ),
    ]

    result = CTEBuilder.build(
        grain_plans=plans,
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=25,
    )

    assert "quota" in result.non_additive_metrics
    assert "quota_attainment" in result.non_additive_metrics
    assert "valid_gmv" not in result.non_additive_metrics
    assert "refund_amount" not in result.non_additive_metrics

    sql, _, lineage_sql = render_query(result.ast, BindContext(), dialect)
    assert "unioned_grains" in sql
    assert "LEFT JOIN" in sql
    assert "cte_sales_quota" in sql
    assert "LIMIT 26" in sql
    if dialect == "postgresql":
        assert "IS NOT DISTINCT FROM" in sql
    else:
        assert "<=>" in sql

    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_having_filters_wraps_output_in_final_metrics_cte(dialect: DialectName) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv", "refund_amount"], domain_ir)

    order_join = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )
    refund_join = JoinPathPlanner.plan_for_grain(
        "refund",
        ["customer.industry", *metric_plan.grain_groups["refund"].filter_field_refs],
        None,
        domain_ir,
    )

    bind_ctx = BindContext()
    p_order_tenant = bind_ctx.add_param("t_acme")
    p_refund_tenant = bind_ctx.add_param("t_acme")
    p_having = bind_ctx.add_param(100000)

    dims = [ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string")]
    plans = [
        GrainSubPlan(
            entity_key="sales_order",
            join_plan=order_join,
            leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
            dim_expressions={"dim_0": exp.column("industry", table=order_join.alias_for("customer.industry"))},
            where_predicates=[
                exp.EQ(this=exp.column("tenant_id", table=order_join.root_alias), expression=p_order_tenant)
            ],
        ),
        GrainSubPlan(
            entity_key="refund",
            join_plan=refund_join,
            leaf_metrics=metric_plan.grain_groups["refund"].leaf_metrics,
            dim_expressions={"dim_0": exp.column("industry", table=refund_join.alias_for("customer.industry"))},
            where_predicates=[
                exp.EQ(this=exp.column("tenant_id", table=refund_join.root_alias), expression=p_refund_tenant)
            ],
        ),
    ]

    result = CTEBuilder.build(
        grain_plans=plans,
        dimensions=dims,
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        having_predicates=[
            exp.GT(this=exp.column("valid_gmv"), expression=p_having),
        ],
        order_by=[OrderByDSL(field="valid_gmv", direction="desc")],
        limit=50,
    )

    sql, params, lineage_sql = render_query(result.ast, bind_ctx, dialect)
    assert "final_metrics" in sql
    assert "SELECT * FROM" in sql
    assert "WHERE" in sql
    assert "ORDER BY" in sql
    assert "LIMIT 51" in sql
    assert params == ["t_acme", "t_acme", 100000]
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_scan_level_join_rls_and_root_where_predicates_and_bind_order(
    dialect: DialectName,
) -> None:
    domain_ir = _build_commerce_ir()
    metric_plan = ExprCompiler.compile_metrics(["valid_gmv"], domain_ir)
    join_plan = JoinPathPlanner.plan_for_grain(
        "sales_order",
        ["customer.industry", *metric_plan.grain_groups["sales_order"].filter_field_refs],
        None,
        domain_ir,
    )

    bind_ctx = BindContext()
    # Add root param BEFORE join param to verify render_query reorders strictly by SQL position
    p_root_tenant = bind_ctx.add_param("tenant_root")
    p_cust_tenant = bind_ctx.add_param("tenant_cust")
    p_industry = bind_ctx.add_param("SaaS")

    cust_alias = join_plan.alias_for("customer.industry")
    sub_plan = GrainSubPlan(
        entity_key="sales_order",
        join_plan=join_plan,
        leaf_metrics=metric_plan.grain_groups["sales_order"].leaf_metrics,
        dim_expressions={"dim_0": exp.column("industry", table=cust_alias)},
        where_predicates=[
            exp.EQ(this=exp.column("tenant_id", table=join_plan.root_alias), expression=p_root_tenant),
            exp.EQ(this=exp.column("industry", table=cust_alias), expression=p_industry),
        ],
        join_rls_predicates={
            cust_alias: [
                exp.EQ(this=exp.column("tenant_id", table=cust_alias), expression=p_cust_tenant)
            ]
        },
    )

    result = CTEBuilder.build(
        grain_plans=[sub_plan],
        dimensions=[ProjectedDimensionSpec(alias="dim_0", output_name="customer.industry", data_type="string")],
        metric_plan=metric_plan,
        domain_ir=domain_ir,
        dialect=dialect,
        limit=20,
    )

    sql, params, lineage_sql = render_query(result.ast, bind_ctx, dialect)
    # JOIN ON ... AND (<rls>) appears before WHERE in SQL
    assert params == ["tenant_cust", "tenant_root", "SaaS"]
    if dialect == "postgresql":
        assert 'AND ("t_to_customer"."tenant_id" = %s)' in sql
    else:
        assert "AND (`t_to_customer`.`tenant_id` = %s)" in sql
    assert isinstance(sqlglot.parse_one(lineage_sql, read=sqlglot_dialect(dialect)), exp.Select)
