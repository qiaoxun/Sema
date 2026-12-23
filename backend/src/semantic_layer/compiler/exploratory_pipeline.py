from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp

from semantic_layer.compiler.ast_guard import ASTGuard
from semantic_layer.compiler.cte_builder import GrainSubPlan, _table_expr_for_node
from semantic_layer.compiler.dialect import BindContext, DialectName, render_query
from semantic_layer.compiler.exploratory_validator import ValidatedExploratoryQuery
from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.compiler.partition_guard import PartitionGuard
from semantic_layer.compiler.pipeline import (
    CompiledQuery,
    OutputColumnSpec,
    _build_filter_predicate,
    _resolve_physical_format,
)
from semantic_layer.compiler.rls_injector import RLSInjector
from semantic_layer.compiler.time_compiler import (
    build_time_bucket_expr,
    build_unwrapped_range_predicates,
    normalize_date_range,
)
from semantic_layer.domain.ir import DomainIR


@dataclass(slots=True)
class ExploratoryCompilerPipeline:
    """Compile one validated, root-grain exploratory aggregate query."""

    rls_injector: Any = field(default_factory=RLSInjector)
    partition_guard: Any = field(default_factory=PartitionGuard)
    ast_guard: Any = field(default_factory=ASTGuard)

    def compile(
        self,
        query: ValidatedExploratoryQuery,
        domain_ir: DomainIR,
        dialect: DialectName = "postgresql",
        caller_context: Any | None = None,
    ) -> CompiledQuery:
        refs = [*query.dimensions]
        if query.time_spec is not None:
            refs.append(query.time_spec)
        refs.extend(f.dimension_ref for f in query.where_filters if f.dimension_ref is not None)
        refs.extend(
            f.dimension_ref
            for aggregate in query.aggregations
            for f in aggregate.filters
            if f.dimension_ref is not None
        )
        join_plan = JoinPathPlanner.plan_for_grain(
            query.root_entity_key, refs, query.join_hints, domain_ir
        )
        bind_ctx = BindContext()
        audit_metadata: list[dict[str, str]] = []
        where = [
            _build_filter_predicate(
                flt,
                exp.column(flt.dimension_ref.dimension.column, table=join_plan.alias_for(flt.dimension_ref)),
                bind_ctx,
            )
            for flt in query.where_filters
            if flt.dimension_ref is not None
        ]
        if query.time_spec is not None and query.time_spec.date_range is not None:
            interval = normalize_date_range(*query.time_spec.date_range, tz_name=domain_ir.timezone)
            where.extend(build_unwrapped_range_predicates(
                exp.column(query.time_spec.dimension.column, table=join_plan.alias_for(query.time_spec)),
                _resolve_physical_format(query.time_spec), interval,
                tz_name=domain_ir.timezone, dialect=dialect,
            ))

        grain = GrainSubPlan(
            entity_key=query.root_entity_key, join_plan=join_plan, where_predicates=where
        )
        guarded = self.partition_guard.enforce(
            grain_plans=[grain], partition_context=query.partition_context,
            domain_ir=domain_ir, dialect=dialect,
        )
        grain = next(iter(guarded or [grain]))
        injected = self.rls_injector.inject(
            grain_plans=[grain], domain_ir=domain_ir, bind_ctx=bind_ctx,
            caller_context=caller_context, audit_metadata=audit_metadata,
        )
        grain = next(iter(injected or [grain]))

        projections: list[exp.Expression] = []
        group_by: list[exp.Expression] = []
        columns: list[OutputColumnSpec] = []
        for ref in query.dimensions:
            expression = exp.column(ref.dimension.column, table=join_plan.alias_for(ref))
            projections.append(expression.copy().as_(ref.dimension.name))
            group_by.append(expression)
            columns.append(OutputColumnSpec(ref.dimension.name, ref.dimension.type, "dimension"))
        if query.time_spec is not None and query.time_spec.granularity != "none":
            ref = query.time_spec
            expression = build_time_bucket_expr(
                exp.column(ref.dimension.column, table=join_plan.alias_for(ref)),
                granularity=ref.granularity, physical_format=_resolve_physical_format(ref), dialect=dialect,
            )
            projections.append(expression.copy().as_(ref.dimension.name))
            group_by.append(expression)
            columns.append(OutputColumnSpec(ref.dimension.name, ref.dimension.type, "time_dimension"))

        for aggregate in query.aggregations:
            condition = self._aggregate_condition(aggregate.filters, join_plan, bind_ctx)
            expression = self._aggregate_expression(aggregate.raw.function, aggregate.field, condition, join_plan)
            projections.append(expression.as_(aggregate.raw.alias))
            if aggregate.raw.function.startswith("count_"):
                output_type = "integer"
            elif aggregate.raw.function == "avg" and aggregate.field and aggregate.field.data_type == "integer":
                output_type = "decimal"
            else:
                output_type = aggregate.field.data_type if aggregate.field else "integer"
            columns.append(OutputColumnSpec(aggregate.raw.alias, output_type, "metric"))

        root_table = _table_expr_for_node(join_plan.root, {}, dialect).as_(join_plan.root_alias)
        core = exp.select(*projections).from_(root_table)
        for node in join_plan.joins:
            on = node.join_on_ast.copy() if node.join_on_ast is not None else exp.true()
            for predicate in grain.join_rls_predicates.get(node.alias, ()):
                on = exp.and_(on, predicate.copy())
            core = core.join(_table_expr_for_node(node, {}, dialect).as_(node.alias), on=on, join_type=node.join_type)
        if grain.where_predicates:
            core = core.where(*(p.copy() for p in grain.where_predicates))
        if group_by:
            core = core.group_by(*(p.copy() for p in group_by))

        outer = exp.select(exp.Star()).from_(exp.to_table("exploratory_result"))
        if query.having:
            outer = outer.where(*[_build_filter_predicate(item, exp.column(item.field), bind_ctx) for item in query.having])
        if query.order_by:
            outer = outer.order_by(*[exp.Ordered(this=exp.column(item.field), desc=item.direction == "desc") for item in query.order_by])
        outer = outer.limit(query.raw.limit + 1).with_("exploratory_result", as_=core)
        final_ast = self.ast_guard.validate(outer, dialect=dialect) or outer
        sql, bind_params, lineage_sql = render_query(final_ast, bind_ctx, dialect)
        return CompiledQuery(sql=sql, bind_params=bind_params, lineage_sql=lineage_sql, dialect=dialect,
            datasource=domain_ir.datasource, effective_limit=query.raw.limit, columns=columns,
            applied_filters=[f.field for f in query.where_filters], audit_metadata=audit_metadata, ast=final_ast)

    @staticmethod
    def _aggregate_condition(filters: Sequence[Any], join_plan: Any, bind_ctx: BindContext) -> exp.Expression | None:
        predicates = [_build_filter_predicate(flt, exp.column(flt.dimension_ref.dimension.column, table=join_plan.alias_for(flt.dimension_ref)), bind_ctx) for flt in filters if flt.dimension_ref is not None]
        if not predicates:
            return None
        condition = predicates[0]
        for predicate in predicates[1:]:
            condition = exp.and_(condition, predicate)
        return condition

    @staticmethod
    def _case(condition: exp.Expression | None, value: exp.Expression, otherwise: exp.Expression | None = None) -> exp.Expression:
        if condition is None:
            return value
        return exp.Case(ifs=[exp.If(this=condition, true=value)], default=otherwise)

    @classmethod
    def _aggregate_expression(cls, function: str, field: Any, condition: exp.Expression | None, join_plan: Any) -> exp.Expression:
        if function == "count_rows":
            value = exp.Literal.number(1)
            return exp.Count(this=exp.Star() if condition is None else cls._case(condition, value))
        assert field is not None
        value = exp.column(field.definition.column, table=join_plan.root_alias)
        if function == "count_non_null":
            non_null = exp.Not(this=exp.Is(this=value.copy(), expression=exp.Null()))
            condition = non_null if condition is None else exp.and_(condition, non_null)
            return exp.Count(this=cls._case(condition, value.copy()))
        if function == "count_distinct":
            return exp.Count(this=exp.Distinct(expressions=[cls._case(condition, value.copy())]))
        if function == "sum":
            return exp.Sum(this=cls._case(condition, value, exp.Literal.number(0)))
        aggregate_type = {"avg": exp.Avg, "min": exp.Min, "max": exp.Max}[function]
        return aggregate_type(this=cls._case(condition, value, exp.Null()))
