from __future__ import annotations

import pytest
from sqlglot import exp

from semantic_layer.compiler.expr_compiler import (
    CompiledLeafMetric,
    ExprCompiler,
    GrainMetricGroup,
    MetricCompilationPlan,
)
from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.domain.ir import DomainIR, build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _build_test_domain_ir() -> DomainIR:
    crm_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "core_crm",
            "datasource": "prod_pg",
            "entities": [
                {
                    "name": "region",
                    "primary_key": "region_id",
                    "physical_source": {"table": "dim.dim_region"},
                    "dimensions": [
                        {"name": "region_name", "column": "region_nm", "type": "string"},
                    ],
                },
                {
                    "name": "customer",
                    "primary_key": "customer_id",
                    "physical_source": {"table": "dim.dim_customer"},
                    "dimensions": [
                        {"name": "tier", "column": "cust_tier", "type": "string"},
                        {"name": "industry", "column": "industry", "type": "string"},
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
            ],
            "metrics": [
                {
                    "name": "active_customers",
                    "type": "atomic",
                    "entity": "customer",
                    "expression": "COUNT_DISTINCT(customer.customer_id)",
                }
            ],
        }
    )
    crm_ir = build_domain_ir(crm_bundle)

    sales_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "prod_pg",
            "imports": [{"domain": "core_crm", "alias": "crm"}],
            "entities": [
                {
                    "name": "sales_order",
                    "primary_key": "order_id",
                    "physical_source": {"table": "dwd.fact_sales_order"},
                    "measures": [
                        {"name": "gmv_amt", "column": "total_amount", "type": "decimal"},
                        {"name": "ending_bal", "column": "ending_balance_amt", "type": "decimal"},
                    ],
                    "dimensions": [
                        {"name": "customer_id", "column": "cust_id", "type": "integer"},
                        {"name": "is_test", "column": "is_test_flag", "type": "integer"},
                        {"name": "order_status", "column": "status_cd", "type": "integer"},
                    ],
                    "relationships": [
                        {
                            "name": "to_customer",
                            "target_entity": "core_crm.customer",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.customer_id = customer.customer_id",
                            "is_default": True,
                        }
                    ],
                },
                {
                    "name": "refund",
                    "primary_key": "refund_id",
                    "physical_source": {"table": "dwd.fact_refund"},
                    "measures": [
                        {"name": "refund_amt", "column": "refund_amount_cents", "type": "decimal"},
                    ],
                    "dimensions": [
                        {"name": "refund_status", "column": "refund_status", "type": "integer"},
                    ],
                },
            ],
            "metrics": [
                {
                    "name": "raw_gmv",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "SUM(gmv_amt)",
                },
                {
                    "name": "paying_customers",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "COUNT_DISTINCT(customer_id)",
                },
                {
                    "name": "order_count",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "COUNT(*)",
                },
                {
                    "name": "valid_gmv",
                    "type": "derived",
                    "base_metric": "raw_gmv",
                    "filters": ["is_test = 0", "order_status IN (2, 3, 4)"],
                },
                {
                    "name": "cancelled_gmv",
                    "type": "derived",
                    "base_metric": "raw_gmv",
                    "filters": ["order_status = 9"],
                },
                {
                    "name": "vip_valid_gmv",
                    "type": "derived",
                    "base_metric": "valid_gmv",
                    "filters": ["to_customer.tier = 'VIP' OR to_customer.tier = 'SVIP'"],
                },
                {
                    "name": "vip_paying_customers",
                    "type": "derived",
                    "base_metric": "paying_customers",
                    "filters": [
                        "to_customer.tier = 'VIP'",
                        "to_customer.to_region.region_name = 'EAST'",
                    ],
                },
                {
                    "name": "vip_order_count",
                    "type": "derived",
                    "base_metric": "order_count",
                    "filters": ["to_customer.tier = 'VIP'"],
                },
                {
                    "name": "direct_paid_gmv",
                    "type": "derived",
                    "entity": "sales_order",
                    "base_expression": "SUM(gmv_amt)",
                    "filters": ["order_status = 2"],
                },
                {
                    "name": "refund_amount",
                    "type": "atomic",
                    "entity": "refund",
                    "expression": "SUM(refund_amt)",
                },
                {
                    "name": "ending_balance",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "SUM(ending_bal)",
                    "non_additive": True,
                },
                {
                    "name": "vip_ending_balance",
                    "type": "derived",
                    "base_metric": "ending_balance",
                    "filters": ["to_customer.tier = 'VIP'"],
                },
                {
                    "name": "aov",
                    "type": "composite",
                    "expression": "valid_gmv / paying_customers",
                },
                {
                    "name": "net_gmv",
                    "type": "composite",
                    "expression": "valid_gmv - refund_amount",
                },
                {
                    "name": "net_aov",
                    "type": "composite",
                    "expression": "net_gmv / paying_customers",
                },
                {
                    "name": "avg_valid_order_gmv",
                    "type": "derived",
                    "entity": "sales_order",
                    "base_expression": "AVG(gmv_amt)",
                    "filters": ["is_test = 0"],
                },
                {
                    "name": "orders_per_customer",
                    "type": "composite",
                    "expression": "order_count / paying_customers",
                },
                {
                    "name": "balance_per_customer",
                    "type": "composite",
                    "expression": "vip_ending_balance / paying_customers",
                },
            ],
        }
    )
    return build_domain_ir(sales_bundle, imported_irs={"core_crm": crm_ir})


def test_recursive_composite_decomposition_and_nullif_protection() -> None:
    domain_ir = _build_test_domain_ir()
    plan = ExprCompiler.compile_metrics(["aov", "net_aov", "orders_per_customer"], domain_ir)

    assert isinstance(plan, MetricCompilationPlan)
    assert set(plan.leaf_metrics.keys()) == {
        "valid_gmv",
        "paying_customers",
        "refund_amount",
        "order_count",
    }
    assert set(plan.grain_groups.keys()) == {"sales_order", "refund"}
    assert plan.is_multi_grain is True

    aov_ast = plan.outer_expressions["aov"]
    assert isinstance(aov_ast, exp.Div)
    assert aov_ast.sql() == "CAST(m_valid_gmv AS DOUBLE) / NULLIF(m_paying_customers, 0)"
    assert (
        aov_ast.sql(dialect="postgres")
        == "CAST(m_valid_gmv AS DOUBLE PRECISION) / NULLIF(m_paying_customers, 0)"
    )

    net_aov_ast = plan.outer_expressions["net_aov"]
    assert isinstance(net_aov_ast, exp.Div)
    assert (
        net_aov_ast.sql()
        == "CAST(m_valid_gmv - m_refund_amount AS DOUBLE) / NULLIF(m_paying_customers, 0)"
    )

    bound_aov = plan.bind_outer_expr(
        "aov",
        {
            "m_valid_gmv": exp.Max(this=exp.column("m_valid_gmv")),
            "m_paying_customers": exp.Max(this=exp.column("m_paying_customers")),
        },
    )
    assert (
        bound_aov.sql()
        == "CAST(MAX(m_valid_gmv) AS DOUBLE) / NULLIF(MAX(m_paying_customers), 0)"
    )

    orders_per_cust_ast = plan.outer_expressions["orders_per_customer"]
    assert (
        orders_per_cust_ast.sql()
        == "CAST(m_order_count AS DOUBLE) / NULLIF(m_paying_customers, 0)"
    )
    assert (
        orders_per_cust_ast.sql(dialect="postgres")
        == "CAST(m_order_count AS DOUBLE PRECISION) / NULLIF(m_paying_customers, 0)"
    )


def test_multi_grain_leaf_partitioning_single_vs_multi() -> None:
    domain_ir = _build_test_domain_ir()

    single_plan = ExprCompiler.compile_metrics(["valid_gmv", "paying_customers"], domain_ir)
    assert list(single_plan.grain_groups.keys()) == ["sales_order"]
    assert single_plan.is_multi_grain is False

    multi_plan = ExprCompiler.compile_metrics(["valid_gmv", "refund_amount"], domain_ir)
    assert set(multi_plan.grain_groups.keys()) == {"sales_order", "refund"}
    assert multi_plan.is_multi_grain is True
    assert isinstance(multi_plan.grain_groups["sales_order"], GrainMetricGroup)
    assert [m.name for m in multi_plan.grain_groups["sales_order"].leaf_metrics] == ["valid_gmv"]
    assert [m.name for m in multi_plan.grain_groups["refund"].leaf_metrics] == ["refund_amount"]


def test_derived_metric_filter_isolation_and_chained_and() -> None:
    domain_ir = _build_test_domain_ir()
    plan = ExprCompiler.compile_metrics(
        [
            "valid_gmv",
            "cancelled_gmv",
            "vip_valid_gmv",
            "vip_paying_customers",
            "vip_order_count",
            "direct_paid_gmv",
            "avg_valid_order_gmv",
        ],
        domain_ir,
    )

    sales_group = plan.grain_groups["sales_order"]
    join_plan = JoinPathPlanner.plan_for_grain(
        "sales_order",
        sales_group.filter_field_refs,
        join_hints=None,
        domain_ir=domain_ir,
    )

    valid_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["valid_gmv"], join_plan, domain_ir
    ).sql()
    cancelled_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["cancelled_gmv"], join_plan, domain_ir
    ).sql()
    vip_valid_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["vip_valid_gmv"], join_plan, domain_ir
    ).sql()
    vip_cust_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["vip_paying_customers"], join_plan, domain_ir
    ).sql()
    vip_count_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["vip_order_count"], join_plan, domain_ir
    ).sql()
    direct_paid_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["direct_paid_gmv"], join_plan, domain_ir
    ).sql()
    avg_valid_sql = ExprCompiler.compile_leaf_expr(
        plan.leaf_metrics["avg_valid_order_gmv"], join_plan, domain_ir
    ).sql()

    assert (
        valid_sql
        == "SUM(CASE WHEN t_sales_order.is_test_flag = 0 AND t_sales_order.status_cd IN (2, 3, 4) "
        "THEN t_sales_order.total_amount ELSE NULL END)"
    )
    assert (
        cancelled_sql
        == "SUM(CASE WHEN t_sales_order.status_cd = 9 "
        "THEN t_sales_order.total_amount ELSE NULL END)"
    )
    assert (
        vip_valid_sql
        == "SUM(CASE WHEN t_sales_order.is_test_flag = 0 AND t_sales_order.status_cd IN (2, 3, 4) "
        "AND (t_to_customer.cust_tier = 'VIP' OR t_to_customer.cust_tier = 'SVIP') "
        "THEN t_sales_order.total_amount ELSE NULL END)"
    )
    assert (
        vip_cust_sql
        == "COUNT(DISTINCT CASE WHEN t_to_customer.cust_tier = 'VIP' "
        "AND t_to_customer__to_region.region_nm = 'EAST' "
        "THEN t_sales_order.cust_id ELSE NULL END)"
    )
    assert (
        vip_count_sql
        == "COUNT(CASE WHEN t_to_customer.cust_tier = 'VIP' THEN 1 ELSE NULL END)"
    )
    assert (
        direct_paid_sql
        == "SUM(CASE WHEN t_sales_order.status_cd = 2 "
        "THEN t_sales_order.total_amount ELSE NULL END)"
    )
    assert (
        avg_valid_sql
        == "AVG(CASE WHEN t_sales_order.is_test_flag = 0 "
        "THEN t_sales_order.total_amount ELSE NULL END)"
    )


def test_derived_filter_field_refs_drive_join_planner_and_imported_metric() -> None:
    domain_ir = _build_test_domain_ir()
    plan = ExprCompiler.compile_metrics(
        ["vip_paying_customers", "crm.active_customers"],
        domain_ir,
    )

    sales_group = plan.grain_groups["sales_order"]
    assert "to_customer.tier" in sales_group.filter_field_refs
    assert "to_customer.to_region.region_name" in sales_group.filter_field_refs

    join_plan = JoinPathPlanner.plan_for_grain(
        "sales_order",
        sales_group.filter_field_refs,
        join_hints=None,
        domain_ir=domain_ir,
    )
    joined_aliases = [node.alias for node in join_plan.joins]
    assert "t_to_customer" in joined_aliases
    assert "t_to_customer__to_region" in joined_aliases

    assert "core_crm.customer" in plan.grain_groups
    crm_leaf = plan.leaf_metrics["core_crm.active_customers"]
    assert isinstance(crm_leaf, CompiledLeafMetric)
    crm_join_plan = JoinPathPlanner.plan_for_grain(
        "core_crm.customer",
        [],
        join_hints=None,
        domain_ir=domain_ir,
    )
    crm_sql = crm_leaf.compile_expr(crm_join_plan, domain_ir).sql()
    assert crm_sql == "COUNT(DISTINCT t_core_crm_customer.customer_id)"


def test_non_additive_metrics_and_metric_definitions_summary() -> None:
    domain_ir = _build_test_domain_ir()
    plan = ExprCompiler.compile_metrics(
        ["valid_gmv", "aov", "balance_per_customer"],
        domain_ir,
    )

    assert "ending_balance" not in plan.non_additive_metrics  # not requested directly
    assert "vip_ending_balance" in plan.non_additive_metrics
    assert "balance_per_customer" in plan.non_additive_metrics
    assert "valid_gmv" not in plan.non_additive_metrics
    assert "aov" not in plan.non_additive_metrics

    assert "valid_gmv" in plan.metric_definitions
    assert "WHERE is_test = 0 AND order_status IN (2, 3, 4)" in plan.metric_definitions["valid_gmv"]
    assert plan.metric_definitions["aov"] == "valid_gmv / paying_customers"
    assert "vip_ending_balance" in plan.metric_definitions
    assert plan.metric_definitions["balance_per_customer"] == "vip_ending_balance / paying_customers"


def test_unknown_and_cyclic_metric_errors() -> None:
    domain_ir = _build_test_domain_ir()

    with pytest.raises(DSLValidationError) as exc_info:
        ExprCompiler.compile_metrics(["nonexistent_metric"], domain_ir)
    assert exc_info.value.error.error_code == "UNKNOWN_METRIC"

    cyclic_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "cyclic",
            "datasource": "prod_pg",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "id",
                    "physical_source": {"table": "dwd.orders"},
                    "measures": [{"name": "amt", "column": "amt", "type": "decimal"}],
                }
            ],
            "metrics": [
                {"name": "m1", "type": "composite", "expression": "m2 + 1"},
                {"name": "m2", "type": "composite", "expression": "m1 + 1"},
            ],
        }
    )
    cyclic_ir = build_domain_ir(cyclic_bundle)
    with pytest.raises(DSLValidationError) as exc_info:
        ExprCompiler.compile_metrics(["m1"], cyclic_ir)
    assert exc_info.value.error.error_code == "INVALID_METRIC_DEFINITION"
