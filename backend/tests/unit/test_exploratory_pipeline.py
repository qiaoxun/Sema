from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlglot import exp

from semantic_layer.compiler.dialect import BindContext
from semantic_layer.compiler.exploratory_pipeline import ExploratoryCompilerPipeline
from semantic_layer.compiler.exploratory_validator import ExploratoryQueryValidator
from semantic_layer.domain.exploratory_dsl import ExploratoryQueryDSL
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _ir():
    return build_domain_ir(DomainBundle.model_validate({
        "version": "1", "domain": "sales", "datasource": "analytics",
        "exploratory_queries": {"enabled": True, "allowed_roles": ["analyst"]},
        "entities": [{"name": "orders", "primary_key": "id", "physical_source": {"table": "fact_orders"},
            "exploratory": {"enabled": True, "mandatory_filters": [{"name": "production", "field": "is_test", "operator": "eq", "value": False}]},
            "measures": [{"name": "amount", "column": "amount", "type": "decimal", "allow_exploratory": True}],
            "dimensions": [{"name": "id", "column": "id", "type": "integer"}, {"name": "region", "column": "region", "type": "string"}, {"name": "is_test", "column": "is_test", "type": "boolean", "hidden": True}]}]
    }))


def _validated(aggregations, **extra):
    request = {"domain": "sales", "root_entity": "orders", "purpose": {"user_question": "q", "reason": "r", "considered_metrics": []}, "aggregations": aggregations, "dimensions": ["orders.region"], "filters": [{"field": "orders.region", "operator": "eq", "value": "west"}], "having": [{"field": "total", "operator": "gt", "value": 1}], "order_by": [{"field": "total", "direction": "desc"}], "limit": 10}
    request.update(extra)
    context = SimpleNamespace(can_execute_exploratory_query=True, roles=("analyst",), allow_unbounded_partition_scan=False)
    return ExploratoryQueryValidator.validate(ExploratoryQueryDSL.model_validate(request), _ir(), context), context


@pytest.mark.parametrize(("function", "expected"), [("count_rows", "COUNT(CASE"), ("count_non_null", "COUNT(CASE"), ("count_distinct", "COUNT(DISTINCT CASE"), ("sum", "SUM(CASE"), ("avg", "AVG(CASE"), ("min", "MIN(CASE"), ("max", "MAX(CASE")])
def test_compiles_each_supported_aggregate_with_conditional_filter(function, expected):
    item = {"function": function, "alias": "total", "filters": [{"field": "orders.region", "operator": "eq", "value": "east"}]}
    if function != "count_rows": item["field"] = "orders.amount"
    validated, context = _validated([item])
    compiled = ExploratoryCompilerPipeline().compile(validated, _ir(), caller_context=context)
    assert expected in compiled.sql.upper()
    assert "exploratory_result" in compiled.sql
    assert compiled.sql.count("%s") == 4  # where, policy, aggregate condition, having


@pytest.mark.parametrize("dialect", ["postgresql", "mysql", "doris"])
def test_outer_alias_having_order_and_limit_are_rendered_for_each_dialect(dialect):
    validated, context = _validated([{"function": "sum", "field": "orders.amount", "alias": "total"}])
    compiled = ExploratoryCompilerPipeline().compile(validated, _ir(), dialect=dialect, caller_context=context)
    sql = compiled.sql.upper()
    assert "EXPLORATORY_RESULT" in sql
    assert "ORDER BY" in sql and "TOTAL" in sql and "DESC" in sql
    assert "LIMIT 11" in sql


class _RootRLS:
    def inject(self, *, grain_plans, bind_ctx: BindContext, **_kwargs):
        plan = grain_plans[0]
        plan.where_predicates.append(
            exp.EQ(
                this=exp.column("tenant_id", table=plan.join_plan.root_alias),
                expression=bind_ctx.add_param("tenant-a"),
            )
        )
        return grain_plans


def test_applies_injected_root_rls_in_the_scan_where_clause():
    validated, context = _validated([
        {"function": "sum", "field": "orders.amount", "alias": "total"}
    ])
    compiled = ExploratoryCompilerPipeline(rls_injector=_RootRLS()).compile(
        validated, _ir(), caller_context=context
    )
    assert '"t_orders"."tenant_id" = %s' in compiled.sql
    assert compiled.bind_params == ["west", False, "tenant-a", 1]


def test_avg_on_integer_measure_reports_decimal_output_type():
    ir = build_domain_ir(DomainBundle.model_validate({
        "version": "1", "domain": "sales", "datasource": "analytics",
        "exploratory_queries": {"enabled": True, "allowed_roles": ["analyst"]},
        "entities": [{"name": "orders", "primary_key": "id", "physical_source": {"table": "fact_orders"},
            "exploratory": {"enabled": True},
            "measures": [{"name": "qty", "column": "qty", "type": "integer", "allow_exploratory": True}],
            "dimensions": [{"name": "region", "column": "region", "type": "string"}]}]
    }))
    request = {
        "domain": "sales", "root_entity": "orders",
        "purpose": {"user_question": "q", "reason": "r", "considered_metrics": []},
        "aggregations": [{"function": "avg", "field": "orders.qty", "alias": "avg_qty"}],
        "dimensions": ["orders.region"], "limit": 10,
    }
    context = SimpleNamespace(can_execute_exploratory_query=True, roles=("analyst",), allow_unbounded_partition_scan=False)
    validated = ExploratoryQueryValidator.validate(ExploratoryQueryDSL.model_validate(request), ir, context)
    compiled = ExploratoryCompilerPipeline().compile(validated, ir, caller_context=context)
    agg_col = next(col for col in compiled.columns if col.name == "avg_qty")
    assert agg_col.type == "decimal"
