from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import sqlglot
from sqlglot import exp

from semantic_layer.auth.cls import MaskStrategy, evaluate_cls_access
from semantic_layer.compiler.ast_guard import ASTGuard
from semantic_layer.compiler.cte_builder import (
    CTEBuilder,
    GrainSubPlan,
    ProjectedDimensionSpec,
)
from semantic_layer.compiler.dialect import BindContext, DialectName, render_query
from semantic_layer.compiler.expr_compiler import (
    ExprCompiler,
    MetricCompilationPlan,
)
from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.compiler.partition_context import PartitionConstraintContext
from semantic_layer.compiler.partition_guard import PartitionGuard
from semantic_layer.compiler.rls_injector import RLSInjector
from semantic_layer.compiler.time_compiler import (
    TimeInterval,
    build_time_bucket_expr,
    build_unwrapped_range_predicates,
    normalize_date_range,
)
from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    SelfHealingError,
    SemanticQueryDSL,
)
from semantic_layer.domain.dsl_validator import (
    DSLValidator,
    ResolvedDimensionRef,
    ValidatedFilter,
)
from semantic_layer.domain.ir import DomainIR

_SYSTEM_MAX_LIMIT = 5000


@runtime_checkable
class PartitionGuardProtocol(Protocol):
    """Stage 4 hook enforcing partition-key guardrails and derived predicates."""

    def enforce(
        self,
        *,
        grain_plans: Sequence[GrainSubPlan],
        partition_context: PartitionConstraintContext,
        domain_ir: DomainIR,
        dialect: DialectName,
    ) -> Sequence[GrainSubPlan] | None: ...


@runtime_checkable
class RLSInjectorProtocol(Protocol):
    """Stage 5 hook injecting fail-closed scan-level RLS predicates."""

    def inject(
        self,
        *,
        grain_plans: Sequence[GrainSubPlan],
        domain_ir: DomainIR,
        bind_ctx: BindContext,
        caller_context: Any | None = None,
        audit_metadata: list[dict[str, str]] | None = None,
    ) -> Sequence[GrainSubPlan] | None: ...


@runtime_checkable
class ASTGuardProtocol(Protocol):
    """Stage 7 hook validating compiled SQLGlot AST against read-only whitelist."""

    def validate(
        self,
        ast: exp.Expression,
        *,
        dialect: DialectName,
    ) -> exp.Expression | None: ...


@dataclass(frozen=True, slots=True)
class OutputColumnSpec:
    """Typed output column descriptor for executed or dry-run query results."""

    name: str
    type: str
    role: Literal["dimension", "time_dimension", "metric"]
    non_additive: bool = False
    mask_strategy: MaskStrategy | None = None


@dataclass(slots=True)
class CompiledQuery:
    """Complete output of the 7-stage deterministic CompilerPipeline."""

    sql: str
    bind_params: list[Any]
    lineage_sql: str
    dialect: DialectName
    datasource: str
    effective_limit: int
    columns: list[OutputColumnSpec]
    non_additive_metrics: set[str] = field(default_factory=set)
    applied_filters: list[str] = field(default_factory=list)
    metric_definitions: dict[str, str] = field(default_factory=dict)
    audit_metadata: list[dict[str, str]] = field(default_factory=list)
    masked_columns: list[str] = field(default_factory=list)
    ast: exp.Expression = field(default_factory=exp.Select)


@dataclass(frozen=True, slots=True)
class _ProjectedDimItem:
    alias: str
    output_name: str
    dim_ref: ResolvedDimensionRef
    role: Literal["dimension", "time_dimension"]


def _raise_error(
    error_code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    suggested_fix: str = "",
) -> None:
    raise DSLValidationError(
        SelfHealingError(
            error_code=error_code,
            http_status=422,
            retryable_by_agent=True,
            message=message,
            details=details or {},
            suggested_fix=suggested_fix,
        )
    )


def _resolve_physical_format(dim_ref: ResolvedDimensionRef) -> str:
    ps = dim_ref.entity.physical_source
    if ps is not None and ps.partition is not None and ps.partition.dimension == dim_ref.dimension.name:
        return ps.partition.physical_format
    return dim_ref.dimension.type


def _can_reach_dimension(
    root_entity: str,
    dim_ref: ResolvedDimensionRef,
    join_hints: Mapping[str, str],
    domain_ir: DomainIR,
) -> bool:
    """Return True if dim_ref is reachable via 1:1/N:1 edges from root_entity."""
    try:
        JoinPathPlanner.plan_for_grain(root_entity, [dim_ref], join_hints, domain_ir)
    except DSLValidationError as exc:
        if exc.error.error_code == "UNREACHABLE_DIMENSION":
            return False
        raise
    return True


def _build_filter_predicate(
    flt: ValidatedFilter,
    col_expr: exp.Expression,
    bind_ctx: BindContext,
) -> exp.Expression:
    op = flt.operator
    val = flt.value
    col = col_expr.copy()

    if op == "eq":
        return exp.EQ(this=col, expression=bind_ctx.add_param(val))
    if op == "neq":
        return exp.NEQ(this=col, expression=bind_ctx.add_param(val))
    if op == "gt":
        return exp.GT(this=col, expression=bind_ctx.add_param(val))
    if op == "gte":
        return exp.GTE(this=col, expression=bind_ctx.add_param(val))
    if op == "lt":
        return exp.LT(this=col, expression=bind_ctx.add_param(val))
    if op == "lte":
        return exp.LTE(this=col, expression=bind_ctx.add_param(val))
    if op == "in":
        return exp.In(this=col, expressions=[bind_ctx.add_param(item) for item in val])
    if op == "not_in":
        return exp.Not(
            this=exp.In(this=col, expressions=[bind_ctx.add_param(item) for item in val])
        )
    if op == "between":
        return exp.Between(
            this=col,
            low=bind_ctx.add_param(val[0]),
            high=bind_ctx.add_param(val[1]),
        )
    if op == "like":
        return exp.Like(this=col, expression=bind_ctx.add_param(val))
    if op == "is_null":
        return exp.Is(this=col, expression=exp.Null())
    if op == "is_not_null":
        return exp.Not(this=exp.Is(this=col, expression=exp.Null()))
    raise ValueError(f"Unsupported filter operator: {op!r}")


def _render_predicate_lineage(
    predicate: exp.Expression,
    bind_ctx: BindContext,
    dialect: DialectName,
) -> str:
    _, _, lineage = render_query(predicate, bind_ctx, dialect)
    return lineage


def _infer_metric_output_type(
    metric_name: str,
    metric_plan: MetricCompilationPlan,
    domain_ir: DomainIR,
) -> str:
    metric = domain_ir.resolve_metric(metric_name)
    if metric is not None and metric.type == "composite":
        outer_ast = metric_plan.outer_expressions[metric_name]
        return "double" if outer_ast.find(exp.Div) is not None else "decimal"

    canonical_name = (
        metric_name
        if metric is None or metric.domain == domain_ir.domain
        else f"{metric.domain}.{metric.name}"
    )
    leaf = metric_plan.leaf_metrics.get(canonical_name)
    if leaf is None:
        return "decimal"

    ast = sqlglot.parse_one(leaf.base_expr_sql)
    if isinstance(ast, exp.Count) or (
        isinstance(ast, exp.Anonymous) and ast.name.upper() == "COUNT_DISTINCT"
    ):
        return "integer"
    if isinstance(ast, exp.Avg) or ast.find(exp.Div) is not None:
        return "double"

    entity = domain_ir.resolve_entity(leaf.entity_key)
    if entity is not None:
        col_types: list[str] = []
        for col in ast.find_all(exp.Column):
            field_name = col.parts[-1].name
            if field_name in entity.measures:
                col_types.append(entity.measures[field_name].type)
            elif field_name in entity.dimensions:
                col_types.append(entity.dimensions[field_name].type)
        if "decimal" in col_types:
            return "decimal"
        if col_types and all(t == "integer" for t in col_types):
            return "integer"
    return "decimal"


class CompilerPipeline:
    """7-stage deterministic semantic DSL-to-SQL compiler."""

    def __init__(
        self,
        rls_injector: RLSInjectorProtocol | None = None,
        partition_guard: PartitionGuardProtocol | None = None,
        ast_guard: ASTGuardProtocol | None = None,
        *,
        max_limit_rows: int = _SYSTEM_MAX_LIMIT,
    ) -> None:
        if max_limit_rows < 1:
            raise ValueError("max_limit_rows must be >= 1")
        self._rls_injector = rls_injector if rls_injector is not None else RLSInjector()
        self._partition_guard = partition_guard if partition_guard is not None else PartitionGuard()
        self._ast_guard = ast_guard if ast_guard is not None else ASTGuard()
        self._max_limit_rows = min(max_limit_rows, _SYSTEM_MAX_LIMIT)

    def compile(
        self,
        dsl: SemanticQueryDSL | Mapping[str, Any],
        domain_ir: DomainIR,
        dialect: DialectName = "postgresql",
        caller_context: Any | None = None,
        *,
        max_limit_rows: int | None = None,
    ) -> CompiledQuery:
        """Execute all 7 compilation stages deterministically and return CompiledQuery."""
        dsl_model = (
            dsl
            if isinstance(dsl, SemanticQueryDSL)
            else SemanticQueryDSL.model_validate(dsl)
        )

        # Stage 1: DSL validation, CLS enforcement & enum normalization
        validated = DSLValidator.validate(dsl_model, domain_ir, caller=caller_context)
        cap = (
            min(max_limit_rows, self._max_limit_rows)
            if max_limit_rows is not None
            else self._max_limit_rows
        )
        effective_limit = max(1, min(validated.raw.limit, cap))

        # Stage 2: Metric expansion & grain partitioning
        metric_plan = ExprCompiler.compile_metrics(validated.raw.metrics, domain_ir)
        grain_entities = list(metric_plan.grain_groups.keys())
        is_multi_grain = len(grain_entities) > 1
        unshared_mode = validated.raw.unshared_dimension_mode

        # Build projected dimension list (dimensions + active time_dimension)
        projected_items: list[_ProjectedDimItem] = []
        for idx, (dim_entry, dim_ref) in enumerate(validated.resolved_dimensions.items()):
            projected_items.append(
                _ProjectedDimItem(
                    alias=f"dim_{idx}",
                    output_name=dim_entry,
                    dim_ref=dim_ref,
                    role="dimension",
                )
            )
        time_spec = validated.time_spec
        if (
            time_spec is not None
            and time_spec.granularity != "none"
            and time_spec.raw not in validated.resolved_dimensions
        ):
            projected_items.append(
                _ProjectedDimItem(
                    alias=f"dim_{len(projected_items)}",
                    output_name=time_spec.raw,
                    dim_ref=time_spec,
                    role="time_dimension",
                )
            )

        # Stage 3: Directed multigraph join planning & unshared dimension/filter checks
        dim_reachable_by: dict[str, set[str]] = {}
        for item in projected_items:
            reachable = {
                ent
                for ent in grain_entities
                if _can_reach_dimension(ent, item.dim_ref, validated.raw.join_hints, domain_ir)
            }
            if not reachable:
                JoinPathPlanner.plan_for_grain(
                    grain_entities[0], [item.dim_ref], validated.raw.join_hints, domain_ir
                )
            missing = [ent for ent in grain_entities if ent not in reachable]
            if missing and is_multi_grain and unshared_mode == "reject":
                _raise_error(
                    "INCOMPATIBLE_DIMENSION_GRAIN",
                    (
                        f"Dimension '{item.output_name}' is not reachable from grain "
                        f"'{missing[0]}'."
                    ),
                    details={
                        "dimension": item.output_name,
                        "missing_from_entity": missing[0],
                        "missing_from_entities": missing,
                        "available_in_entities": sorted(reachable),
                    },
                    suggested_fix=(
                        f"Drop dimension '{item.output_name}' or set "
                        "unshared_dimension_mode to 'null_pad' or 'broadcast'."
                    ),
                )
            dim_reachable_by[item.alias] = reachable

        time_reachable_by: set[str] = set()
        if time_spec is not None:
            time_reachable_by = {
                ent
                for ent in grain_entities
                if _can_reach_dimension(ent, time_spec, validated.raw.join_hints, domain_ir)
            }
            if not time_reachable_by:
                JoinPathPlanner.plan_for_grain(
                    grain_entities[0], [time_spec], validated.raw.join_hints, domain_ir
                )
            missing_time = [ent for ent in grain_entities if ent not in time_reachable_by]
            if missing_time and is_multi_grain and unshared_mode == "reject":
                _raise_error(
                    "INCOMPATIBLE_DIMENSION_GRAIN",
                    (
                        f"time_dimension '{time_spec.raw}' is not reachable from grain "
                        f"'{missing_time[0]}'."
                    ),
                    details={
                        "dimension": time_spec.raw,
                        "missing_from_entity": missing_time[0],
                        "missing_from_entities": missing_time,
                        "available_in_entities": sorted(time_reachable_by),
                    },
                    suggested_fix=(
                        "Use a conformed time_dimension or set unshared_dimension_mode "
                        "to 'null_pad' or 'broadcast'."
                    ),
                )

        filter_targets: list[tuple[ValidatedFilter, set[str]]] = []
        for flt in validated.where_filters:
            assert flt.dimension_ref is not None
            if flt.scope_entity_key is not None:
                if flt.scope_entity_key not in metric_plan.grain_groups:
                    _raise_error(
                        "INVALID_FILTER",
                        (
                            f"scope_entity '{flt.scope_entity_key}' on filter '{flt.field}' "
                            f"is not an active metric grain ({', '.join(grain_entities)})."
                        ),
                        details={
                            "field": flt.field,
                            "scope_entity": flt.scope_entity_key,
                            "active_grains": grain_entities,
                        },
                        suggested_fix=(
                            f"Set scope_entity to one of: {', '.join(grain_entities)}."
                        ),
                    )
                filter_targets.append((flt, {flt.scope_entity_key}))
                continue

            reachable = {
                ent
                for ent in grain_entities
                if _can_reach_dimension(
                    ent, flt.dimension_ref, validated.raw.join_hints, domain_ir
                )
            }
            if not reachable:
                JoinPathPlanner.plan_for_grain(
                    grain_entities[0], [flt.dimension_ref], validated.raw.join_hints, domain_ir
                )
            missing_flt = [ent for ent in grain_entities if ent not in reachable]
            if missing_flt and is_multi_grain:
                _raise_error(
                    "UNSCOPED_UNSHARED_FILTER",
                    (
                        f"Filter on unshared dimension '{flt.field}' is not reachable from "
                        f"grain '{missing_flt[0]}' and requires 'scope_entity'."
                    ),
                    details={
                        "field": flt.field,
                        "missing_from_entity": missing_flt[0],
                        "available_in_entities": sorted(reachable),
                    },
                    suggested_fix=(
                        f"Specify scope_entity='{min(reachable)}' on the filter "
                        f"for '{flt.field}'."
                    ),
                )
            filter_targets.append((flt, reachable))

        time_interval: TimeInterval | None = None
        if time_spec is not None and time_spec.date_range is not None:
            time_interval = normalize_date_range(
                time_spec.date_range[0],
                time_spec.date_range[1],
                tz_name=domain_ir.timezone,
            )

        bind_ctx = BindContext()
        audit_metadata: list[dict[str, str]] = []
        applied_filters: list[str] = []
        seen_applied: set[str] = set()

        def _record_applied(text: str) -> None:
            if text not in seen_applied:
                seen_applied.add(text)
                applied_filters.append(text)

        grain_plans: list[GrainSubPlan] = []
        for entity_key, group in metric_plan.grain_groups.items():
            grain_refs: list[ResolvedDimensionRef | str] = list(group.filter_field_refs)
            for item in projected_items:
                if entity_key in dim_reachable_by[item.alias]:
                    grain_refs.append(item.dim_ref)
            if time_spec is not None and entity_key in time_reachable_by:
                grain_refs.append(time_spec)
            for flt, targets in filter_targets:
                if entity_key in targets and flt.dimension_ref is not None:
                    grain_refs.append(flt.dimension_ref)

            join_plan = JoinPathPlanner.plan_for_grain(
                entity_key,
                grain_refs,
                validated.raw.join_hints,
                domain_ir,
            )

            dim_expressions: dict[str, exp.Expression | None] = {}
            for item in projected_items:
                if entity_key not in dim_reachable_by[item.alias]:
                    dim_expressions[item.alias] = None
                    continue
                col_expr = exp.column(
                    item.dim_ref.dimension.column,
                    table=join_plan.alias_for(item.dim_ref),
                )
                if item.dim_ref.granularity is not None and item.dim_ref.granularity != "none":
                    dim_expressions[item.alias] = build_time_bucket_expr(
                        col_expr,
                        granularity=item.dim_ref.granularity,
                        physical_format=_resolve_physical_format(item.dim_ref),
                        dialect=dialect,
                    )
                else:
                    dim_expressions[item.alias] = col_expr

            where_predicates: list[exp.Expression] = []
            # Stage 4 (time lowering): half-open date_range predicates
            if (
                time_spec is not None
                and time_interval is not None
                and entity_key in time_reachable_by
            ):
                td_col = exp.column(
                    time_spec.dimension.column,
                    table=join_plan.alias_for(time_spec),
                )
                range_preds = build_unwrapped_range_predicates(
                    td_col,
                    _resolve_physical_format(time_spec),
                    time_interval,
                    tz_name=domain_ir.timezone,
                    dialect=dialect,
                )
                where_predicates.extend(range_preds)
                _record_applied(
                    " AND ".join(
                        _render_predicate_lineage(p, bind_ctx, dialect) for p in range_preds
                    )
                )

            for flt, targets in filter_targets:
                if entity_key not in targets or flt.dimension_ref is None:
                    continue
                flt_col = exp.column(
                    flt.dimension_ref.dimension.column,
                    table=join_plan.alias_for(flt.dimension_ref),
                )
                pred = _build_filter_predicate(flt, flt_col, bind_ctx)
                where_predicates.append(pred)
                _record_applied(_render_predicate_lineage(pred, bind_ctx, dialect))

            is_coarse = (
                unshared_mode == "broadcast"
                and is_multi_grain
                and any(expr is None for expr in dim_expressions.values())
            )
            grain_plans.append(
                GrainSubPlan(
                    entity_key=entity_key,
                    join_plan=join_plan,
                    leaf_metrics=list(group.leaf_metrics),
                    dim_expressions=dim_expressions,
                    where_predicates=where_predicates,
                    is_broadcast_coarse=is_coarse,
                )
            )

        # Stage 4 hook: partition-key guardrails
        if self._partition_guard is not None:
            partition_context = PartitionConstraintContext.from_validated_dsl(
                validated,
                caller_context=caller_context,
            )
            guarded_plans = self._partition_guard.enforce(
                grain_plans=grain_plans,
                partition_context=partition_context,
                domain_ir=domain_ir,
                dialect=dialect,
            )
            if guarded_plans is not None:
                grain_plans = list(guarded_plans)
            for plan in grain_plans:
                for predicate in plan.partition_predicates:
                    _record_applied(_render_predicate_lineage(predicate, bind_ctx, dialect))

        # Stage 5 hook: scan-level RLS injection
        if self._rls_injector is not None:
            rls_plans = self._rls_injector.inject(
                grain_plans=grain_plans,
                domain_ir=domain_ir,
                bind_ctx=bind_ctx,
                caller_context=caller_context,
                audit_metadata=audit_metadata,
            )
            if rls_plans is not None:
                grain_plans = list(rls_plans)

        # Stage 6: Per-grain CTE + UNION ALL / broadcast + HAVING wrapper
        having_predicates: list[exp.Expression] = []
        for flt in validated.having_filters:
            pred = _build_filter_predicate(flt, exp.column(flt.field), bind_ctx)
            having_predicates.append(pred)
            _record_applied(_render_predicate_lineage(pred, bind_ctx, dialect))

        projected_dims = [
            ProjectedDimensionSpec(
                alias=item.alias,
                output_name=item.output_name,
                data_type=item.dim_ref.dimension.type,
            )
            for item in projected_items
        ]
        cte_result = CTEBuilder.build(
            grain_plans=grain_plans,
            dimensions=projected_dims,
            metric_plan=metric_plan,
            domain_ir=domain_ir,
            dialect=dialect,
            having_predicates=having_predicates,
            order_by=validated.raw.order_by,
            limit=effective_limit,
            applied_filters=applied_filters,
        )

        # Stage 7: Read-only AST guard & multi-dialect rendering
        final_ast: exp.Expression = cte_result.ast
        if self._ast_guard is not None:
            validated_ast = self._ast_guard.validate(final_ast, dialect=dialect)
            if validated_ast is not None:
                final_ast = validated_ast

        sql, bind_params, lineage_sql = render_query(final_ast, bind_ctx, dialect)

        masked_columns: list[str] = []
        columns: list[OutputColumnSpec] = []
        for item in projected_items:
            action, mask_strat = (
                evaluate_cls_access(
                    caller_context,
                    sensitivity=item.dim_ref.dimension.sensitivity,
                    cls_policy=item.dim_ref.dimension.cls_policy,
                )
                if caller_context is not None
                else ("allow_raw", None)
            )
            effective_mask: MaskStrategy | None = mask_strat if action == "mask" else None
            if effective_mask is not None:
                masked_columns.append(item.output_name)
            columns.append(
                OutputColumnSpec(
                    name=item.output_name,
                    type=item.dim_ref.dimension.type,
                    role=item.role,
                    mask_strategy=effective_mask,
                )
            )
        for metric_name in metric_plan.requested_metrics:
            columns.append(
                OutputColumnSpec(
                    name=metric_name,
                    type=_infer_metric_output_type(metric_name, metric_plan, domain_ir),
                    role="metric",
                    non_additive=(metric_name in cte_result.non_additive_metrics),
                )
            )

        return CompiledQuery(
            sql=sql,
            bind_params=bind_params,
            lineage_sql=lineage_sql,
            dialect=dialect,
            datasource=domain_ir.datasource,
            effective_limit=effective_limit,
            columns=columns,
            non_additive_metrics=cte_result.non_additive_metrics,
            applied_filters=cte_result.applied_filters,
            metric_definitions=cte_result.metric_definitions,
            audit_metadata=audit_metadata,
            masked_columns=masked_columns,
            ast=final_ast,
        )
