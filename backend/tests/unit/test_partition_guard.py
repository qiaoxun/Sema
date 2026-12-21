from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlglot import exp

from semantic_layer.compiler.cte_builder import GrainSubPlan
from semantic_layer.compiler.dialect import BindContext, render_query
from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.compiler.partition_context import PartitionConstraintContext
from semantic_layer.compiler.partition_guard import PartitionGuard
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    FilterConditionDSL,
    SemanticQueryDSL,
    TimeDimensionDSL,
)
from semantic_layer.domain.dsl_validator import DSLValidator
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _ir(*, derived: bool = False, assume_no_future: bool = False, max_days: int = 366, require_filter: bool = True):
    partition = {
        "column": "dt",
        "dimension": "dt",
        "physical_format": "date",
        "require_filter": require_filter,
        "max_range_days": max_days,
        "assume_no_future_partitions": assume_no_future,
    }
    if derived:
        partition["derived_from"] = {"dimension": "created_at", "buffer_days_before": 1, "buffer_days_after": 2}
    bundle = DomainBundle.model_validate({
        "version": "1", "domain": "sales", "datasource": "warehouse",
        "entities": [{
            "name": "orders", "primary_key": "id",
            "physical_source": {"table": "fact.orders", "partition": partition},
            "measures": [{"name": "amount", "column": "amount", "type": "decimal"}],
            "dimensions": [
                {"name": "dt", "column": "dt", "type": "date"},
                {"name": "created_at", "column": "created_at", "type": "datetime"},
            ],
        }],
        "metrics": [{"name": "amount", "type": "atomic", "entity": "orders", "expression": "SUM(amount)"}],
    })
    return build_domain_ir(bundle)


def _joined_date_ir():
    bundle = DomainBundle.model_validate({
        "version": "1", "domain": "sales", "datasource": "warehouse",
        "entities": [
            {
                "name": "orders", "primary_key": "id",
                "physical_source": {"table": "fact.orders", "partition": {
                    "column": "dt", "dimension": "dt", "physical_format": "date",
                    "require_filter": True, "max_range_days": 366,
                }},
                "relationships": [{
                    "name": "calendar", "target_entity": "calendar",
                    "cardinality": "many_to_one", "join_on": "orders.dt = calendar.date",
                }],
                "measures": [{"name": "amount", "column": "amount", "type": "decimal"}],
                "dimensions": [{"name": "dt", "column": "dt", "type": "date"}],
            },
            {
                "name": "calendar", "primary_key": "id",
                "physical_source": {"table": "dim.calendar"},
                "dimensions": [{"name": "date", "column": "date", "type": "date"}],
            },
        ],
        "metrics": [{"name": "amount", "type": "atomic", "entity": "orders", "expression": "SUM(amount)"}],
    })
    return build_domain_ir(bundle)


def _multiple_joined_date_ir():
    bundle = DomainBundle.model_validate({
        "version": "1", "domain": "sales", "datasource": "warehouse",
        "entities": [
            {
                "name": "orders", "primary_key": "id",
                "physical_source": {"table": "fact.orders", "partition": {
                    "column": "dt", "dimension": "dt", "physical_format": "date",
                    "require_filter": True, "max_range_days": 366,
                }},
                "relationships": [
                    {
                        "name": "primary_calendar", "target_entity": "calendar_primary",
                        "cardinality": "many_to_one", "join_on": "orders.calendar_id = calendar_primary.id",
                    },
                    {
                        "name": "event_calendar", "target_entity": "calendar_event",
                        "cardinality": "many_to_one", "join_on": "orders.dt = calendar_event.date",
                    },
                ],
                "measures": [{"name": "amount", "column": "amount", "type": "decimal"}],
                "dimensions": [{"name": "dt", "column": "dt", "type": "date"}],
            },
            {
                "name": "calendar_primary", "primary_key": "id",
                "physical_source": {"table": "dim.calendar_primary"},
                "dimensions": [{"name": "date", "column": "date", "type": "date"}],
            },
            {
                "name": "calendar_event", "primary_key": "id",
                "physical_source": {"table": "dim.calendar_event"},
                "dimensions": [{"name": "date", "column": "date", "type": "date"}],
            },
        ],
        "metrics": [{"name": "amount", "type": "atomic", "entity": "orders", "expression": "SUM(amount)"}],
    })
    return build_domain_ir(bundle)


def test_pipeline_accepts_bounded_partition_time_range_and_injects_root_predicate() -> None:
    result = CompilerPipeline().compile(
        SemanticQueryDSL(
            metrics=["amount"],
            time_dimension=TimeDimensionDSL(name="orders.dt", date_range=["2026-01-01", "2026-01-03"]),
        ),
        _ir(),
    )
    assert '"t_orders"."dt" >= \'2026-01-01\'' in result.sql
    assert '"t_orders"."dt" < \'2026-01-04\'' in result.sql


def test_partition_guard_derives_buffered_bounds_from_event_time() -> None:
    result = CompilerPipeline().compile(
        SemanticQueryDSL(
            metrics=["amount"],
            filters=[FilterConditionDSL(field="orders.created_at", operator="between", value=["2026-01-10", "2026-01-10"])],
        ),
        _ir(derived=True),
    )
    assert '"t_orders"."dt" >= \'2026-01-09\'' in result.sql
    assert '"t_orders"."dt" < \'2026-01-13\'' in result.sql


def test_partition_guard_propagates_joined_date_dimension_without_derived_rule() -> None:
    result = CompilerPipeline().compile(
        SemanticQueryDSL(
            metrics=["amount"],
            filters=[FilterConditionDSL(
                field="calendar.date", operator="between", value=["2026-01-10", "2026-01-12"]
            )],
        ),
        _joined_date_ir(),
    )
    assert '"t_orders"."dt" >= \'2026-01-10\'' in result.sql
    assert '"t_orders"."dt" < \'2026-01-13\'' in result.sql


def test_partition_guard_rejects_missing_and_oversized_ranges() -> None:
    with pytest.raises(DSLValidationError) as missing:
        CompilerPipeline().compile(SemanticQueryDSL(metrics=["amount"]), _ir())
    assert missing.value.error.error_code == "MISSING_PARTITION_FILTER"

    with pytest.raises(DSLValidationError) as oversized:
        CompilerPipeline().compile(
            SemanticQueryDSL(
                metrics=["amount"],
                time_dimension=TimeDimensionDSL(name="orders.dt", date_range=["2026-01-01", "2027-01-01"]),
            ),
            _ir(max_days=30),
        )
    assert oversized.value.error.error_code == "PARTITION_RANGE_EXCEEDED"


def test_partition_guard_copies_plan_without_required_partition() -> None:
    ir = _ir(require_filter=False)
    original = GrainSubPlan(
        entity_key="orders",
        join_plan=JoinPathPlanner.plan_for_grain("orders", [], {}, ir),
    )
    validated = DSLValidator.validate(SemanticQueryDSL(metrics=["amount"]), ir)
    output = PartitionGuard().enforce(
        grain_plans=[original],
        partition_context=PartitionConstraintContext.from_validated_dsl(validated),
        domain_ir=ir,
        dialect="postgresql",
    )[0]
    assert output is not original
    assert output.join_plan is not original.join_plan


def test_partition_guard_copies_plan_when_unbounded_allowed() -> None:
    ir = _ir()
    original = GrainSubPlan(
        entity_key="orders",
        join_plan=JoinPathPlanner.plan_for_grain("orders", [], {}, ir),
    )
    validated = DSLValidator.validate(SemanticQueryDSL(metrics=["amount"]), ir)
    output = PartitionGuard().enforce(
        grain_plans=[original],
        partition_context=PartitionConstraintContext.from_validated_dsl(
            validated,
            caller_context=SimpleNamespace(allow_unbounded_partition_scan=True),
        ),
        domain_ir=ir,
        dialect="postgresql",
    )[0]
    assert output is not original
    assert output.join_plan is not original.join_plan


def test_partition_guard_deep_copies_existing_predicates_without_reordering_binds() -> None:
    ir = _ir()
    bind_ctx = BindContext()
    existing = exp.EQ(
        this=exp.column("status", table="t_orders"),
        expression=bind_ctx.add_param("paid"),
    )
    original = GrainSubPlan(
        entity_key="orders",
        join_plan=JoinPathPlanner.plan_for_grain("orders", [], {}, ir),
        where_predicates=[existing],
    )
    validated = DSLValidator.validate(
        SemanticQueryDSL(
            metrics=["amount"],
            time_dimension=TimeDimensionDSL(
                name="orders.dt", date_range=["2026-01-01", "2026-01-03"]
            ),
        ),
        ir,
    )

    output = PartitionGuard().enforce(
        grain_plans=[original],
        partition_context=PartitionConstraintContext.from_validated_dsl(validated),
        domain_ir=ir,
        dialect="postgresql",
    )[0]

    assert output.where_predicates[0] is not existing
    assert all(
        left is not right
        for index, left in enumerate(output.where_predicates)
        for right in output.where_predicates[index + 1 :]
    )
    query = exp.select("*").from_("orders").where(*output.where_predicates)
    sql, bind_params, lineage_sql = render_query(query, bind_ctx, "postgresql")
    assert '"status" = %s' in sql
    assert '"dt" >= \'2026-01-01\'' in sql
    assert '"dt" < \'2026-01-04\'' in sql
    assert bind_params == ["paid"]
    assert '"status" = \'paid\'' in lineage_sql


def test_partition_guard_caps_lower_only_filter_at_tomorrow() -> None:
    result = CompilerPipeline(
        partition_guard=PartitionGuard(clock=lambda: __import__("datetime").datetime(2026, 12, 10, 12, 0))
    ).compile(
        SemanticQueryDSL(
            metrics=["amount"],
            filters=[FilterConditionDSL(field="orders.dt", operator="gte", value="2026-12-01")],
        ),
        _ir(assume_no_future=True),
    )
    assert "2026-12-01" in result.sql


def test_partition_guard_accepts_bounded_filter_range() -> None:
    result = CompilerPipeline().compile(
        SemanticQueryDSL(
            metrics=["amount"],
            filters=[FilterConditionDSL(field="orders.dt", operator="between", value=["2026-01-01", "2026-01-03"])],
        ),
        _ir(),
    )
    assert "2026-01-04" in result.sql


def test_partition_guard_allows_authorized_unbounded_scan() -> None:
    result = CompilerPipeline().compile(
        SemanticQueryDSL(metrics=["amount"]),
        _ir(),
        caller_context=SimpleNamespace(allow_unbounded_partition_scan=True),
    )
    assert result.effective_limit == 500


def test_partition_guard_uses_inclusive_date_equality_as_half_open_day() -> None:
    interval = PartitionGuard()._filter_interval(
        SimpleNamespace(operator="eq", value="2026-01-10"), _ir()
    )

    assert interval is not None
    assert interval.end - interval.start == timedelta(days=1)


def test_partition_guard_uses_minimum_half_open_timestamp_for_equality() -> None:
    interval = PartitionGuard()._filter_interval(
        SimpleNamespace(operator="eq", value="2026-01-10T12:34:56.123456"), _ir()
    )

    assert interval is not None
    assert interval.end - interval.start == timedelta(microseconds=1)


def test_partition_guard_does_not_propagate_between_same_named_columns_on_other_alias() -> None:
    ir = _multiple_joined_date_ir()
    join_plan = JoinPathPlanner.plan_for_grain(
        "orders", ["primary_calendar.date", "event_calendar.date"], {}, ir
    )
    plan = GrainSubPlan(entity_key="orders", join_plan=join_plan)
    primary_date = SimpleNamespace(
        entity_key="calendar_primary", dimension=SimpleNamespace(column="date")
    )

    assert [node.entity_key for node in join_plan.joins] == [
        "calendar_primary",
        "calendar_event",
    ]
    assert not PartitionGuard._equi_joined(plan, primary_date, "dt")


def test_partition_guard_requires_direct_equi_join_columns() -> None:
    ir = _joined_date_ir()
    join_plan = JoinPathPlanner.plan_for_grain("orders", ["calendar.date"], {}, ir)
    plan = GrainSubPlan(entity_key="orders", join_plan=join_plan)
    node = join_plan.joins[0]
    node.join_on_ast = exp.EQ(
        this=exp.column("dt", table=join_plan.root_alias),
        expression=exp.Add(
            this=exp.column("date", table=node.alias), expression=exp.Literal.number(1)
        ),
    )
    calendar_date = SimpleNamespace(
        entity_key="calendar", dimension=SimpleNamespace(column="date")
    )

    assert not PartitionGuard._equi_joined(plan, calendar_date, "dt")


def test_partition_guard_rejects_ambiguous_unresolved_entity_alias() -> None:
    ir = _multiple_joined_date_ir()
    join_plan = JoinPathPlanner.plan_for_grain(
        "orders", ["primary_calendar.date", "event_calendar.date"], {}, ir
    )
    plan = GrainSubPlan(entity_key="orders", join_plan=join_plan)
    calendar_date = SimpleNamespace(
        entity_key="calendar", dimension=SimpleNamespace(column="date")
    )

    assert not PartitionGuard._equi_joined(plan, calendar_date, "dt")


def test_default_future_cap_clock_is_aware() -> None:
    assert PartitionGuard()._clock().tzinfo is not None


def test_partition_guard_uses_injectable_clock_for_future_cap() -> None:
    from datetime import UTC, datetime

    fixed_now = datetime(2026, 2, 10, 12, 0, tzinfo=UTC)
    result = CompilerPipeline(
        partition_guard=PartitionGuard(clock=lambda: fixed_now)
    ).compile(
        SemanticQueryDSL(
            metrics=["amount"],
            filters=[FilterConditionDSL(field="orders.dt", operator="gte", value="2026-02-01")],
        ),
        _ir(assume_no_future=True),
    )
    assert "2026-02-11" in result.sql


def test_partition_guard_rejects_unrelated_root_date_dimension() -> None:
    bundle = DomainBundle.model_validate({
        "version": "1",
        "domain": "sales",
        "datasource": "warehouse",
        "entities": [{
            "name": "orders",
            "primary_key": "id",
            "physical_source": {
                "table": "fact.orders",
                "partition": {
                    "column": "dt",
                    "dimension": "dt",
                    "physical_format": "date",
                    "require_filter": True,
                    "max_range_days": 30,
                },
            },
            "measures": [{"name": "amount", "column": "amount", "type": "decimal"}],
            "dimensions": [
                {"name": "dt", "column": "dt", "type": "date"},
                {"name": "shipped_at", "column": "shipped_at", "type": "datetime"},
            ],
        }],
        "metrics": [{"name": "amount", "type": "atomic", "entity": "orders", "expression": "SUM(amount)"}],
    })
    ir = build_domain_ir(bundle)

    with pytest.raises(DSLValidationError) as exc_info:
        CompilerPipeline().compile(
            SemanticQueryDSL(
                metrics=["amount"],
                filters=[
                    FilterConditionDSL(
                        field="orders.shipped_at",
                        operator="between",
                        value=["2026-01-01", "2026-01-05"],
                    )
                ],
            ),
            ir,
        )
    assert exc_info.value.error.error_code == "MISSING_PARTITION_FILTER"

    with pytest.raises(DSLValidationError) as time_exc:
        CompilerPipeline().compile(
            SemanticQueryDSL(
                metrics=["amount"],
                time_dimension=TimeDimensionDSL(
                    name="orders.shipped_at",
                    date_range=["2026-01-01", "2026-01-05"],
                ),
            ),
            ir,
        )
    assert time_exc.value.error.error_code == "MISSING_PARTITION_FILTER"
