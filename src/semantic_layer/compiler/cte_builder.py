from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from semantic_layer.compiler.dialect import (
    DialectName,
    null_safe_eq,
    sqlglot_dialect,
    typed_null_expr,
)
from semantic_layer.compiler.expr_compiler import (
    CompiledLeafMetric,
    MetricCompilationPlan,
)
from semantic_layer.compiler.join_planner import JoinPlan, JoinTreeNode
from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    OrderByDSL,
    SelfHealingError,
)
from semantic_layer.domain.ir import DomainIR

_MAX_IDENT_LEN = 63
_HASH_SUFFIX_LEN = 8
_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")


def _sanitize_ident(name: str) -> str:
    cleaned = _NON_IDENT_RE.sub("_", name.strip()).strip("_")
    return cleaned or "grain"


def _truncate_ident(name: str) -> str:
    if len(name) <= _MAX_IDENT_LEN:
        return name
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:_HASH_SUFFIX_LEN]
    prefix_len = _MAX_IDENT_LEN - 1 - _HASH_SUFFIX_LEN
    return f"{name[:prefix_len]}_{digest}"


def _virtual_view_cte_name(entity_key: str) -> str:
    return _truncate_ident(f"vv_{_sanitize_ident(entity_key)}")


def _wrap_if_or(node: exp.Expression) -> exp.Expression:
    return exp.Paren(this=node) if isinstance(node, exp.Or) else node


def _wrap_paren(node: exp.Expression) -> exp.Expression:
    return node if isinstance(node, exp.Paren) else exp.Paren(this=node)


def _table_expr_for_node(
    node: JoinTreeNode,
    vv_ctes: dict[str, exp.Expression],
    dialect: DialectName,
) -> exp.Table:
    ps = node.entity.physical_source
    if ps is not None and ps.virtual_view:
        vv_name = _virtual_view_cte_name(node.entity_key)
        if vv_name not in vv_ctes:
            vv_ctes[vv_name] = sqlglot.parse_one(
                ps.virtual_view,
                read=sqlglot_dialect(dialect),
            )
        return exp.to_table(vv_name)
    if ps is not None and ps.table:
        return exp.to_table(ps.table)
    return exp.to_table(node.entity.name)


def _infer_metric_null_type(leaf: CompiledLeafMetric, domain_ir: DomainIR) -> str:
    """Infer a dialect-compatible SQL type name for typed NULL union placeholders."""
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
        if any(t in {"double", "float"} for t in col_types):
            return "double"

    return "decimal"


@dataclass(frozen=True, slots=True)
class ProjectedDimensionSpec:
    """Aligned output dimension specification across grain sub-plans."""

    alias: str
    output_name: str
    data_type: str = "string"


@dataclass(slots=True)
class GrainSubPlan:
    """Per-grain execution sub-plan for CTE compilation."""

    entity_key: str
    join_plan: JoinPlan
    leaf_metrics: list[CompiledLeafMetric] = field(default_factory=list)
    dim_expressions: dict[str, exp.Expression | None] = field(default_factory=dict)
    where_predicates: list[exp.Expression] = field(default_factory=list)
    partition_predicates: list[exp.Expression] = field(default_factory=list)
    join_rls_predicates: dict[str, list[exp.Expression]] = field(default_factory=dict)
    cte_name: str = ""
    is_broadcast_coarse: bool = False

    def __post_init__(self) -> None:
        if not self.cte_name:
            self.cte_name = _truncate_ident(f"cte_{_sanitize_ident(self.entity_key)}")


@dataclass(slots=True)
class CTEBuildResult:
    """Compiled SQLGlot query AST and lineage/safety metadata."""

    ast: exp.Select
    non_additive_metrics: set[str] = field(default_factory=set)
    applied_filters: list[str] = field(default_factory=list)
    metric_definitions: dict[str, str] = field(default_factory=dict)


class CTEBuilder:
    """Stage 6 compiler building anti-fan-out CTEs, UNION ALL merges, and HAVING wrappers."""

    @classmethod
    def build(
        cls,
        *,
        grain_plans: Sequence[GrainSubPlan],
        dimensions: Sequence[ProjectedDimensionSpec],
        metric_plan: MetricCompilationPlan,
        domain_ir: DomainIR,
        dialect: DialectName = "postgresql",
        having_predicates: Sequence[exp.Expression] | None = None,
        order_by: Sequence[OrderByDSL] | None = None,
        limit: int = 500,
        applied_filters: Sequence[str] | None = None,
    ) -> CTEBuildResult:
        """Assemble the complete SQLGlot AST for single-grain, multi-grain, or broadcast queries."""
        if not grain_plans:
            raise ValueError("CTEBuilder.build requires at least one GrainSubPlan.")
        if limit < 1:
            raise ValueError("limit must be >= 1.")

        having_list = list(having_predicates or ())
        order_list = list(order_by or ())
        non_additive = set(metric_plan.non_additive_metrics)

        vv_ctes: dict[str, exp.Expression] = {}
        ordered_ctes: list[tuple[str, exp.Expression]] = []

        has_broadcast = any(plan.is_broadcast_coarse for plan in grain_plans)
        if len(grain_plans) == 1 and not has_broadcast:
            core_select = cls._build_single_grain_select(
                grain=grain_plans[0],
                dimensions=dimensions,
                metric_plan=metric_plan,
                domain_ir=domain_ir,
                dialect=dialect,
                vv_ctes=vv_ctes,
            )
        elif has_broadcast:
            core_select = cls._build_broadcast_select(
                grain_plans=grain_plans,
                dimensions=dimensions,
                metric_plan=metric_plan,
                domain_ir=domain_ir,
                dialect=dialect,
                vv_ctes=vv_ctes,
                ordered_ctes=ordered_ctes,
                non_additive=non_additive,
            )
        else:
            core_select = cls._build_multi_grain_select(
                grain_plans=grain_plans,
                dimensions=dimensions,
                metric_plan=metric_plan,
                domain_ir=domain_ir,
                dialect=dialect,
                vv_ctes=vv_ctes,
                ordered_ctes=ordered_ctes,
            )

        if having_list:
            ordered_ctes.append(("final_metrics", core_select))
            outer = (
                exp.select(exp.Star())
                .from_(exp.to_table("final_metrics"))
                .where(*[pred.copy() for pred in having_list])
            )
        else:
            outer = core_select

        if order_list:
            order_nodes = [
                exp.Ordered(
                    this=exp.Column(this=exp.to_identifier(item.field)),
                    desc=(item.direction == "desc"),
                )
                for item in order_list
            ]
            outer = outer.order_by(*order_nodes)

        outer = outer.limit(limit + 1)

        # Attach virtual_view CTEs first, then grain/merge/final_metrics CTEs in order.
        for cte_name, cte_ast in (*vv_ctes.items(), *ordered_ctes):
            outer = outer.with_(cte_name, as_=cte_ast)

        return CTEBuildResult(
            ast=outer,
            non_additive_metrics=non_additive,
            applied_filters=list(applied_filters or ()),
            metric_definitions=dict(metric_plan.metric_definitions),
        )

    @classmethod
    def _build_single_grain_select(
        cls,
        *,
        grain: GrainSubPlan,
        dimensions: Sequence[ProjectedDimensionSpec],
        metric_plan: MetricCompilationPlan,
        domain_ir: DomainIR,
        dialect: DialectName,
        vv_ctes: dict[str, exp.Expression],
    ) -> exp.Select:
        select_exprs: list[exp.Expression] = []
        group_by_exprs: list[exp.Expression] = []

        for dim in dimensions:
            dim_expr = grain.dim_expressions.get(dim.alias)
            if dim_expr is not None:
                select_exprs.append(dim_expr.copy().as_(dim.output_name))
                group_by_exprs.append(dim_expr.copy())
            else:
                select_exprs.append(typed_null_expr(dim.data_type, dialect).as_(dim.output_name))

        leaf_bindings = {
            leaf.cte_alias: leaf.compile_expr(grain.join_plan, domain_ir)
            for leaf in grain.leaf_metrics
        }
        for req_name in metric_plan.requested_metrics:
            outer_expr = metric_plan.bind_outer_expr(req_name, leaf_bindings)
            select_exprs.append(outer_expr.as_(req_name))

        return cls._attach_scan_clauses(
            select_exprs=select_exprs,
            group_by_exprs=group_by_exprs,
            grain=grain,
            vv_ctes=vv_ctes,
            dialect=dialect,
        )

    @classmethod
    def _build_grain_cte_select(
        cls,
        *,
        grain: GrainSubPlan,
        dimensions: Sequence[ProjectedDimensionSpec],
        domain_ir: DomainIR,
        dialect: DialectName,
        vv_ctes: dict[str, exp.Expression],
        include_missing_dims: bool,
    ) -> exp.Select:
        select_exprs: list[exp.Expression] = []
        group_by_exprs: list[exp.Expression] = []

        for dim in dimensions:
            dim_expr = grain.dim_expressions.get(dim.alias)
            if dim_expr is not None:
                select_exprs.append(dim_expr.copy().as_(dim.alias))
                group_by_exprs.append(dim_expr.copy())
            elif include_missing_dims:
                select_exprs.append(typed_null_expr(dim.data_type, dialect).as_(dim.alias))

        for leaf in grain.leaf_metrics:
            leaf_expr = leaf.compile_expr(grain.join_plan, domain_ir)
            select_exprs.append(leaf_expr.as_(leaf.cte_alias))

        return cls._attach_scan_clauses(
            select_exprs=select_exprs,
            group_by_exprs=group_by_exprs,
            grain=grain,
            vv_ctes=vv_ctes,
            dialect=dialect,
        )

    @staticmethod
    def _attach_scan_clauses(
        *,
        select_exprs: Sequence[exp.Expression],
        group_by_exprs: Sequence[exp.Expression],
        grain: GrainSubPlan,
        vv_ctes: dict[str, exp.Expression],
        dialect: DialectName,
    ) -> exp.Select:
        root_table = _table_expr_for_node(grain.join_plan.root, vv_ctes, dialect).as_(
            grain.join_plan.root.alias
        )
        query = exp.select(*select_exprs).from_(root_table)

        for node in grain.join_plan.joins:
            join_table = _table_expr_for_node(node, vv_ctes, dialect).as_(node.alias)
            on_expr = node.join_on_ast.copy() if node.join_on_ast is not None else exp.true()
            rls_preds = grain.join_rls_predicates.get(node.alias, ())
            for rls_pred in rls_preds:
                on_expr = exp.And(
                    this=_wrap_if_or(on_expr),
                    expression=_wrap_paren(rls_pred.copy()),
                )
            query = query.join(join_table, on=on_expr, join_type=node.join_type)

        if grain.where_predicates:
            query = query.where(*[pred.copy() for pred in grain.where_predicates])

        if group_by_exprs:
            query = query.group_by(*group_by_exprs)

        return query

    @classmethod
    def _build_union_all_cte(
        cls,
        *,
        grain_plans: Sequence[GrainSubPlan],
        dimensions: Sequence[ProjectedDimensionSpec],
        all_leaves: Sequence[CompiledLeafMetric],
        domain_ir: DomainIR,
        dialect: DialectName,
    ) -> exp.Expression:
        branches: list[exp.Select] = []
        for grain in grain_plans:
            grain_leaf_aliases = {leaf.cte_alias for leaf in grain.leaf_metrics}
            cols: list[exp.Expression] = [exp.column(dim.alias) for dim in dimensions]
            for leaf in all_leaves:
                if leaf.cte_alias in grain_leaf_aliases:
                    cols.append(exp.column(leaf.cte_alias))
                else:
                    null_type = _infer_metric_null_type(leaf, domain_ir)
                    cols.append(typed_null_expr(null_type, dialect).as_(leaf.cte_alias))
            branches.append(exp.select(*cols).from_(exp.to_table(grain.cte_name)))

        return functools.reduce(
            lambda left, right: exp.union(left, right, distinct=False),
            branches,
        )

    @staticmethod
    def _collect_all_leaves(grain_plans: Sequence[GrainSubPlan]) -> list[CompiledLeafMetric]:
        seen: set[str] = set()
        leaves: list[CompiledLeafMetric] = []
        for grain in grain_plans:
            for leaf in grain.leaf_metrics:
                if leaf.cte_alias not in seen:
                    seen.add(leaf.cte_alias)
                    leaves.append(leaf)
        return leaves

    @classmethod
    def _build_multi_grain_select(
        cls,
        *,
        grain_plans: Sequence[GrainSubPlan],
        dimensions: Sequence[ProjectedDimensionSpec],
        metric_plan: MetricCompilationPlan,
        domain_ir: DomainIR,
        dialect: DialectName,
        vv_ctes: dict[str, exp.Expression],
        ordered_ctes: list[tuple[str, exp.Expression]],
    ) -> exp.Select:
        for grain in grain_plans:
            cte_select = cls._build_grain_cte_select(
                grain=grain,
                dimensions=dimensions,
                domain_ir=domain_ir,
                dialect=dialect,
                vv_ctes=vv_ctes,
                include_missing_dims=True,
            )
            ordered_ctes.append((grain.cte_name, cte_select))

        all_leaves = cls._collect_all_leaves(grain_plans)
        unioned_ast = cls._build_union_all_cte(
            grain_plans=grain_plans,
            dimensions=dimensions,
            all_leaves=all_leaves,
            domain_ir=domain_ir,
            dialect=dialect,
        )
        ordered_ctes.append(("unioned_grains", unioned_ast))

        leaf_bindings = {
            leaf.cte_alias: exp.Max(this=exp.column(leaf.cte_alias))
            for leaf in all_leaves
        }
        select_exprs: list[exp.Expression] = [
            exp.column(dim.alias).as_(dim.output_name) for dim in dimensions
        ]
        for req_name in metric_plan.requested_metrics:
            outer_expr = metric_plan.bind_outer_expr(req_name, leaf_bindings)
            select_exprs.append(outer_expr.as_(req_name))

        outer = exp.select(*select_exprs).from_(exp.to_table("unioned_grains"))
        if dimensions:
            outer = outer.group_by(*(exp.column(dim.alias) for dim in dimensions))
        return outer

    @classmethod
    def _build_broadcast_select(
        cls,
        *,
        grain_plans: Sequence[GrainSubPlan],
        dimensions: Sequence[ProjectedDimensionSpec],
        metric_plan: MetricCompilationPlan,
        domain_ir: DomainIR,
        dialect: DialectName,
        vv_ctes: dict[str, exp.Expression],
        ordered_ctes: list[tuple[str, exp.Expression]],
        non_additive: set[str],
    ) -> exp.Select:
        finer_grains = [plan for plan in grain_plans if not plan.is_broadcast_coarse]
        coarse_grains = [plan for plan in grain_plans if plan.is_broadcast_coarse]
        if not finer_grains:
            raise DSLValidationError(
                SelfHealingError(
                    error_code="INVALID_BROADCAST_PLAN",
                    http_status=422,
                    retryable_by_agent=True,
                    message="Broadcast merge requires at least one finer-grain sub-plan.",
                    suggested_fix="Ensure at least one grain is finer than the broadcast grain.",
                )
            )

        for grain in finer_grains:
            cte_select = cls._build_grain_cte_select(
                grain=grain,
                dimensions=dimensions,
                domain_ir=domain_ir,
                dialect=dialect,
                vv_ctes=vv_ctes,
                include_missing_dims=True,
            )
            ordered_ctes.append((grain.cte_name, cte_select))

        finer_leaves = cls._collect_all_leaves(finer_grains)
        if len(finer_grains) == 1:
            finer_source = finer_grains[0].cte_name
        else:
            unioned_ast = cls._build_union_all_cte(
                grain_plans=finer_grains,
                dimensions=dimensions,
                all_leaves=finer_leaves,
                domain_ir=domain_ir,
                dialect=dialect,
            )
            ordered_ctes.append(("unioned_grains", unioned_ast))

            merged_exprs: list[exp.Expression] = [exp.column(dim.alias) for dim in dimensions]
            for leaf in finer_leaves:
                merged_exprs.append(
                    exp.Max(this=exp.column(leaf.cte_alias)).as_(leaf.cte_alias)
                )
            merged_select = exp.select(*merged_exprs).from_(exp.to_table("unioned_grains"))
            if dimensions:
                merged_select = merged_select.group_by(
                    *(exp.column(dim.alias) for dim in dimensions)
                )
            ordered_ctes.append(("merged_finer", merged_select))
            finer_source = "merged_finer"

        for coarse in coarse_grains:
            coarse_select = cls._build_grain_cte_select(
                grain=coarse,
                dimensions=dimensions,
                domain_ir=domain_ir,
                dialect=dialect,
                vv_ctes=vv_ctes,
                include_missing_dims=False,
            )
            ordered_ctes.append((coarse.cte_name, coarse_select))

        leaf_bindings: dict[str, exp.Expression] = {
            leaf.cte_alias: exp.column(leaf.cte_alias, table=finer_source)
            for leaf in finer_leaves
        }
        broadcast_aliases: set[str] = set()
        for coarse in coarse_grains:
            for leaf in coarse.leaf_metrics:
                leaf_bindings[leaf.cte_alias] = exp.column(leaf.cte_alias, table=coarse.cte_name)
                broadcast_aliases.add(leaf.cte_alias)
                non_additive.add(leaf.name)

        for req_name in metric_plan.requested_metrics:
            outer_ast = metric_plan.outer_expressions[req_name]
            if any(
                not col.table and col.name in broadcast_aliases
                for col in outer_ast.find_all(exp.Column)
            ):
                non_additive.add(req_name)

        select_exprs: list[exp.Expression] = [
            exp.column(dim.alias, table=finer_source).as_(dim.output_name)
            for dim in dimensions
        ]
        for req_name in metric_plan.requested_metrics:
            outer_expr = metric_plan.bind_outer_expr(req_name, leaf_bindings)
            select_exprs.append(outer_expr.as_(req_name))

        joined = exp.select(*select_exprs).from_(exp.to_table(finer_source))
        for coarse in coarse_grains:
            shared_dims = [
                dim for dim in dimensions if coarse.dim_expressions.get(dim.alias) is not None
            ]
            if shared_dims:
                eq_nodes = [
                    null_safe_eq(
                        exp.column(dim.alias, table=finer_source),
                        exp.column(dim.alias, table=coarse.cte_name),
                        dialect,
                    )
                    for dim in shared_dims
                ]
                on_cond: exp.Expression = functools.reduce(
                    lambda left, right: exp.And(this=left, expression=right),
                    eq_nodes,
                )
            else:
                on_cond = exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(1))
            joined = joined.join(
                exp.to_table(coarse.cte_name),
                on=on_cond,
                join_type="left",
            )

        return joined
