from __future__ import annotations

import functools
import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import sqlglot
from sqlglot import errors as sqlglot_errors
from sqlglot import exp

from semantic_layer.compiler.join_planner import JoinPlan, JoinTreeNode
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError
from semantic_layer.domain.ir import DomainIR, EntityIR, MetricIR

_MAX_ALIAS_LEN = 63
_HASH_SUFFIX_LEN = 8
_NON_IDENT_RE = re.compile(r"[^A-Za-z0-9_]+")
_AGGREGATE_NODES = (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max)


def _raise_error(
    error_code: str,
    message: str,
    *,
    details: dict[str, object] | None = None,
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


def _sanitize_ident(name: str) -> str:
    cleaned = _NON_IDENT_RE.sub("_", name.strip()).strip("_")
    return cleaned or "metric"


def _make_cte_alias(canonical_name: str) -> str:
    raw = f"m_{_sanitize_ident(canonical_name)}"
    if len(raw) <= _MAX_ALIAS_LEN:
        return raw
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:_HASH_SUFFIX_LEN]
    prefix_len = _MAX_ALIAS_LEN - 1 - _HASH_SUFFIX_LEN
    return f"{raw[:prefix_len]}_{digest}"


def _canonical_metric_name(metric: MetricIR, domain_ir: DomainIR) -> str:
    if metric.domain == domain_ir.domain:
        return metric.name
    return f"{metric.domain}.{metric.name}"


def _resolve_metric_in_domain(
    ref_name: str,
    context_domain: str,
    domain_ir: DomainIR,
) -> MetricIR | None:
    if context_domain != domain_ir.domain and "." not in ref_name:
        imported = domain_ir.imported_metrics.get(f"{context_domain}.{ref_name}")
        if imported is not None:
            return imported
    return domain_ir.resolve_metric(ref_name)


def _resolve_entity_key_in_domain(
    entity_ref: str,
    context_domain: str,
    domain_ir: DomainIR,
) -> str | None:
    if context_domain != domain_ir.domain and "." not in entity_ref:
        imported_key = domain_ir.resolve_entity_key(f"{context_domain}.{entity_ref}")
        if imported_key is not None:
            return imported_key
    return domain_ir.resolve_entity_key(entity_ref)


def _parse_expr(sql_text: str, *, context: str) -> exp.Expression:
    try:
        statements = [stmt for stmt in sqlglot.parse(sql_text) if stmt is not None]
    except sqlglot_errors.ParseError as exc:
        _raise_error(
            "INVALID_METRIC_DEFINITION",
            f"Failed to parse {context}: {exc}",
            details={"sql": sql_text},
        )
        raise AssertionError("unreachable")
    if len(statements) != 1:
        _raise_error(
            "INVALID_METRIC_DEFINITION",
            f"Expected single SQL expression in {context}, got {len(statements)}.",
            details={"sql": sql_text},
        )
    return statements[0]


def _unwrap_paren(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_zero_nullif(node: exp.Expression) -> bool:
    if not isinstance(node, exp.Nullif):
        return False
    rhs = node.expression
    return isinstance(rhs, exp.Literal) and not rhs.is_string and rhs.name == "0"


def _wrap_division_nodes(node: exp.Expression) -> exp.Expression:
    """Protect every division node against zero denominators and integer truncation."""

    def _transform(cur: exp.Expression) -> exp.Expression:
        if not isinstance(cur, exp.Div):
            return cur
        left = _unwrap_paren(cur.this)
        right = _unwrap_paren(cur.expression)
        cast_left = exp.Cast(this=left, to=exp.DataType.build("DOUBLE"))
        nullif_right = (
            right
            if _is_zero_nullif(right)
            else exp.Nullif(this=right, expression=exp.Literal.number(0))
        )
        return exp.Div(this=cast_left, expression=nullif_right)

    return node.transform(_transform)


def _normalize_count_distinct(node: exp.Expression) -> exp.Expression:
    """Normalize COUNT_DISTINCT(x) into SQLGlot Count(Distinct(x))."""

    def _transform(cur: exp.Expression) -> exp.Expression:
        if isinstance(cur, exp.Anonymous) and cur.name.upper() == "COUNT_DISTINCT":
            return exp.Count(
                this=exp.Distinct(expressions=[arg.copy() for arg in cur.expressions])
            )
        return cur

    return node.transform(_transform)


def _physical_column_name(entity: EntityIR, semantic_field: str) -> str:
    if semantic_field in entity.measures:
        return entity.measures[semantic_field].column
    if semantic_field in entity.dimensions:
        return entity.dimensions[semantic_field].column
    return semantic_field


def _resolve_field_node(
    col: exp.Column,
    join_plan: JoinPlan,
    domain_ir: DomainIR,
    *,
    context_domain: str,
) -> JoinTreeNode:
    parts = [part.name for part in col.parts]
    field_ref = ".".join(parts)
    if field_ref in join_plan.field_nodes:
        return join_plan.node_for(field_ref)
    if len(parts) == 1:
        return join_plan.root
    if (
        len(parts) == 2
        and _resolve_entity_key_in_domain(parts[0], context_domain, domain_ir)
        == join_plan.root_entity
    ):
        return join_plan.root
    return join_plan.node_for(field_ref)


def _bind_columns(
    tree: exp.Expression,
    join_plan: JoinPlan,
    domain_ir: DomainIR,
    *,
    context_domain: str,
) -> exp.Expression:
    """Rewrite all column identifiers to (node.alias, physical_column)."""

    def _transform(cur: exp.Expression) -> exp.Expression:
        if not isinstance(cur, exp.Column):
            return cur
        node = _resolve_field_node(
            cur,
            join_plan,
            domain_ir,
            context_domain=context_domain,
        )
        semantic_field = cur.parts[-1].name
        physical_col = _physical_column_name(node.entity, semantic_field)
        return exp.Column(
            this=exp.to_identifier(physical_col),
            table=exp.to_identifier(node.alias),
        )

    return tree.transform(_transform)


def _combine_filters_and(filter_asts: Sequence[exp.Expression]) -> exp.Expression:
    def _wrap(pred: exp.Expression) -> exp.Expression:
        return exp.Paren(this=pred) if isinstance(pred, exp.Or) else pred

    return functools.reduce(
        lambda left, right: exp.And(this=_wrap(left), expression=_wrap(right)),
        filter_asts,
    )


def _apply_conditional_aggregation(
    expr_ast: exp.Expression,
    cond: exp.Expression,
) -> exp.Expression:
    """Wrap every aggregate node argument in CASE WHEN <cond> THEN <arg> ELSE NULL END."""

    def _case(value_expr: exp.Expression) -> exp.Case:
        return exp.Case(
            ifs=[exp.If(this=cond.copy(), true=value_expr)],
            default=exp.Null(),
        )

    def _transform(cur: exp.Expression) -> exp.Expression:
        if not isinstance(cur, _AGGREGATE_NODES):
            return cur

        cloned = cur.copy()
        if isinstance(cloned, exp.Count):
            if isinstance(cloned.this, exp.Distinct):
                cloned.this.set(
                    "expressions",
                    [_case(item.copy()) for item in cloned.this.expressions],
                )
            elif isinstance(cloned.this, exp.Star):
                cloned.set("this", _case(exp.Literal.number(1)))
            else:
                cloned.set("this", _case(cloned.this.copy()))
            return cloned

        cloned.set("this", _case(cloned.this.copy()))
        return cloned

    return expr_ast.transform(_transform)


@dataclass(frozen=True, slots=True)
class CompiledLeafMetric:
    """Decomposed atomic or derived leaf metric anchored to a single grain entity."""

    name: str
    cte_alias: str
    metric: MetricIR
    entity_key: str
    base_expr_sql: str
    filter_sqls: tuple[str, ...] = ()
    filter_field_refs: tuple[str, ...] = ()
    non_additive: bool = False

    def compile_expr(
        self,
        join_plan: JoinPlan,
        domain_ir: DomainIR,
        *,
        apply_filters: bool = True,
    ) -> exp.Expression:
        """Compile this leaf metric into a join-bound SQLGlot AST expression."""
        return ExprCompiler.compile_leaf_expr(
            self,
            join_plan,
            domain_ir,
            apply_filters=apply_filters,
        )


@dataclass(slots=True)
class GrainMetricGroup:
    """Leaf metrics and derived-filter field references partitioned by grain entity."""

    entity_key: str
    leaf_metrics: list[CompiledLeafMetric] = field(default_factory=list)
    filter_field_refs: list[str] = field(default_factory=list)
    _leaf_names: set[str] = field(default_factory=set, repr=False, compare=False)
    _seen_filter_refs: set[str] = field(default_factory=set, repr=False, compare=False)

    def add_leaf(self, leaf: CompiledLeafMetric) -> None:
        if leaf.name in self._leaf_names:
            return
        self._leaf_names.add(leaf.name)
        self.leaf_metrics.append(leaf)
        for ref in leaf.filter_field_refs:
            if ref not in self._seen_filter_refs:
                self._seen_filter_refs.add(ref)
                self.filter_field_refs.append(ref)


@dataclass(slots=True)
class MetricCompilationPlan:
    """Stage 2 output: grain-partitioned leaves, outer composite ASTs, and metadata."""

    requested_metrics: list[str]
    grain_groups: dict[str, GrainMetricGroup]
    leaf_metrics: dict[str, CompiledLeafMetric]
    outer_expressions: dict[str, exp.Expression]
    non_additive_metrics: set[str] = field(default_factory=set)
    metric_definitions: dict[str, str] = field(default_factory=dict)

    @property
    def is_multi_grain(self) -> bool:
        return len(self.grain_groups) > 1

    def bind_outer_expr(
        self,
        metric_name: str,
        leaf_bindings: Mapping[str, exp.Expression],
    ) -> exp.Expression:
        """Clone outer AST for metric_name and substitute leaf CTE alias columns."""
        outer = self.outer_expressions[metric_name].copy()

        def _replace(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Column) and not node.table and node.name in leaf_bindings:
                return leaf_bindings[node.name].copy()
            return node

        return outer.transform(_replace)


class ExprCompiler:
    """Decomposes composite/derived metrics into grain-partitioned leaf expressions."""

    @classmethod
    def compile_metrics(
        cls,
        metric_names: Sequence[str],
        domain_ir: DomainIR,
    ) -> MetricCompilationPlan:
        """Expand requested metrics recursively into leaf grain groups and outer ASTs."""
        grain_groups: dict[str, GrainMetricGroup] = {}
        leaf_metrics: dict[str, CompiledLeafMetric] = {}
        outer_expressions: dict[str, exp.Expression] = {}
        non_additive_metrics: set[str] = set()
        metric_definitions: dict[str, str] = {}

        def _ensure_leaf(metric: MetricIR) -> CompiledLeafMetric:
            canonical_name = _canonical_metric_name(metric, domain_ir)
            if canonical_name in leaf_metrics:
                return leaf_metrics[canonical_name]

            leaf = cls._resolve_leaf_metric(
                metric=metric,
                canonical_name=canonical_name,
                domain_ir=domain_ir,
            )
            leaf_metrics[canonical_name] = leaf
            group = grain_groups.get(leaf.entity_key)
            if group is None:
                group = GrainMetricGroup(entity_key=leaf.entity_key)
                grain_groups[leaf.entity_key] = group
            group.add_leaf(leaf)

            metric_definitions[canonical_name] = (
                f"{leaf.base_expr_sql} WHERE {' AND '.join(leaf.filter_sqls)}"
                if leaf.filter_sqls
                else leaf.base_expr_sql
            )
            if leaf.non_additive:
                non_additive_metrics.add(canonical_name)
            return leaf

        def _expand_composite(
            metric: MetricIR,
            visiting: tuple[str, ...],
        ) -> tuple[exp.Expression, bool]:
            canonical_name = _canonical_metric_name(metric, domain_ir)
            if canonical_name in visiting:
                cycle = " -> ".join([*visiting, canonical_name])
                _raise_error(
                    "INVALID_METRIC_DEFINITION",
                    f"Cyclic composite metric dependency detected: {cycle}",
                    details={"metric": canonical_name, "cycle": [*visiting, canonical_name]},
                )

            if not metric.expression:
                _raise_error(
                    "INVALID_METRIC_DEFINITION",
                    f"Composite metric '{canonical_name}' is missing 'expression'.",
                    details={"metric": canonical_name},
                )

            raw_ast = _parse_expr(
                metric.expression,
                context=f"composite metric '{canonical_name}'",
            )
            next_visiting = (*visiting, canonical_name)
            dep_non_additive = metric.non_additive

            def _subst_dep(node: exp.Expression) -> exp.Expression:
                nonlocal dep_non_additive
                if not isinstance(node, exp.Column):
                    return node
                ref_name = ".".join(part.name for part in node.parts)
                dep = _resolve_metric_in_domain(ref_name, metric.domain, domain_ir)
                if dep is None:
                    _raise_error(
                        "UNKNOWN_METRIC",
                        f"Composite metric '{canonical_name}' references unknown metric '{ref_name}'.",
                        details={"metric": canonical_name, "dependency": ref_name},
                    )
                    raise AssertionError("unreachable")

                if dep.type == "composite":
                    dep_ast, dep_is_na = _expand_composite(dep, next_visiting)
                    dep_non_additive = dep_non_additive or dep_is_na
                    return dep_ast.copy()

                leaf = _ensure_leaf(dep)
                dep_non_additive = dep_non_additive or leaf.non_additive
                return exp.Column(this=exp.to_identifier(leaf.cte_alias))

            expanded = _wrap_division_nodes(raw_ast.transform(_subst_dep))
            metric_definitions[canonical_name] = metric.expression.strip()
            if dep_non_additive:
                non_additive_metrics.add(canonical_name)
            return expanded, dep_non_additive

        for req_name in metric_names:
            metric = domain_ir.resolve_metric(req_name)
            if metric is None:
                _raise_error(
                    "UNKNOWN_METRIC",
                    f"Unknown metric '{req_name}' in domain '{domain_ir.domain}'.",
                    details={"metric": req_name},
                    suggested_fix="Call get_model_details or search_metrics for valid metric names.",
                )
                raise AssertionError("unreachable")

            canonical_name = _canonical_metric_name(metric, domain_ir)
            if metric.type == "composite":
                outer_ast, is_non_additive = _expand_composite(metric, ())
                outer_expressions[req_name] = outer_ast
                if req_name != canonical_name:
                    metric_definitions[req_name] = metric_definitions[canonical_name]
                if is_non_additive:
                    non_additive_metrics.add(req_name)
            else:
                leaf = _ensure_leaf(metric)
                outer_expressions[req_name] = exp.Column(this=exp.to_identifier(leaf.cte_alias))
                if req_name != canonical_name:
                    metric_definitions[req_name] = metric_definitions[canonical_name]
                if leaf.non_additive:
                    non_additive_metrics.add(req_name)

        return MetricCompilationPlan(
            requested_metrics=list(metric_names),
            grain_groups=grain_groups,
            leaf_metrics=leaf_metrics,
            outer_expressions=outer_expressions,
            non_additive_metrics=non_additive_metrics,
            metric_definitions=metric_definitions,
        )

    @classmethod
    def _resolve_leaf_metric(
        cls,
        *,
        metric: MetricIR,
        canonical_name: str,
        domain_ir: DomainIR,
    ) -> CompiledLeafMetric:
        """Flatten derived -> derived -> atomic chains into a single CompiledLeafMetric."""
        chain: list[MetricIR] = []
        seen: set[str] = set()
        current: MetricIR | None = metric

        while current is not None:
            cur_key = _canonical_metric_name(current, domain_ir)
            if cur_key in seen:
                _raise_error(
                    "INVALID_METRIC_DEFINITION",
                    f"Cyclic derived metric chain detected at '{cur_key}'.",
                    details={"metric": canonical_name, "cycle_at": cur_key},
                )
            seen.add(cur_key)
            chain.append(current)

            if current.type == "atomic":
                break
            if current.type == "derived":
                if current.base_expression is not None:
                    break
                if current.base_metric is None:
                    _raise_error(
                        "INVALID_METRIC_DEFINITION",
                        f"Derived metric '{cur_key}' requires 'base_metric' or 'base_expression'.",
                        details={"metric": cur_key},
                    )
                    raise AssertionError("unreachable")
                nxt = _resolve_metric_in_domain(current.base_metric, current.domain, domain_ir)
                if nxt is None:
                    _raise_error(
                        "UNKNOWN_METRIC",
                        f"Derived metric '{cur_key}' references unknown base_metric '{current.base_metric}'.",
                        details={"metric": cur_key, "base_metric": current.base_metric},
                    )
                if nxt is not None and nxt.type == "composite":
                    _raise_error(
                        "INVALID_METRIC_DEFINITION",
                        f"Derived metric '{cur_key}' cannot derive from composite metric '{nxt.name}'.",
                        details={"metric": cur_key, "base_metric": nxt.name},
                    )
                current = nxt
                continue

            _raise_error(
                "INVALID_METRIC_DEFINITION",
                f"Unexpected metric type '{current.type}' in leaf resolution for '{canonical_name}'.",
                details={"metric": canonical_name},
            )

        base_metric = chain[-1]
        base_expr_sql = (
            base_metric.expression
            if base_metric.type == "atomic"
            else base_metric.base_expression
        )
        if not base_expr_sql:
            _raise_error(
                "INVALID_METRIC_DEFINITION",
                f"Leaf metric '{canonical_name}' has no SQL aggregation expression.",
                details={"metric": canonical_name},
            )
            raise AssertionError("unreachable")

        if not base_metric.entity:
            _raise_error(
                "UNKNOWN_ENTITY",
                f"Metric '{canonical_name}' has no base entity.",
                details={"metric": canonical_name},
            )
            raise AssertionError("unreachable")

        entity_key = _resolve_entity_key_in_domain(
            base_metric.entity,
            base_metric.domain,
            domain_ir,
        )
        if entity_key is None:
            _raise_error(
                "UNKNOWN_ENTITY",
                f"Metric '{canonical_name}' references unknown entity '{base_metric.entity}'.",
                details={"metric": canonical_name, "entity": base_metric.entity},
            )
            raise AssertionError("unreachable")

        # Collect filters from base -> outer so AND combination mirrors inheritance order.
        ordered_filters: list[str] = []
        for item in reversed(chain):
            ordered_filters.extend(item.filters)

        filter_field_refs: list[str] = []
        seen_refs: set[str] = set()
        for flt_sql in ordered_filters:
            flt_ast = _parse_expr(
                flt_sql,
                context=f"filter '{flt_sql}' on metric '{canonical_name}'",
            )
            for col in flt_ast.find_all(exp.Column):
                ref = ".".join(part.name for part in col.parts)
                if ref not in seen_refs:
                    seen_refs.add(ref)
                    filter_field_refs.append(ref)

        return CompiledLeafMetric(
            name=canonical_name,
            cte_alias=_make_cte_alias(canonical_name),
            metric=metric,
            entity_key=entity_key,
            base_expr_sql=base_expr_sql.strip(),
            filter_sqls=tuple(ordered_filters),
            filter_field_refs=tuple(filter_field_refs),
            non_additive=any(item.non_additive for item in chain),
        )

    @classmethod
    def compile_leaf_expr(
        cls,
        leaf: CompiledLeafMetric,
        join_plan: JoinPlan,
        domain_ir: DomainIR,
        *,
        apply_filters: bool = True,
    ) -> exp.Expression:
        """Compile a leaf metric's expression AST with JoinPlan aliases and conditional agg."""
        expr_ast = _parse_expr(
            leaf.base_expr_sql,
            context=f"leaf metric '{leaf.name}'",
        )
        expr_ast = _normalize_count_distinct(expr_ast)
        expr_ast = _bind_columns(
            expr_ast,
            join_plan,
            domain_ir,
            context_domain=leaf.metric.domain,
        )

        if apply_filters and leaf.filter_sqls:
            bound_filters = [
                _bind_columns(
                    _parse_expr(flt_sql, context=f"filter on metric '{leaf.name}'"),
                    join_plan,
                    domain_ir,
                    context_domain=leaf.metric.domain,
                )
                for flt_sql in leaf.filter_sqls
            ]
            combined_cond = _combine_filters_and(bound_filters)
            expr_ast = _apply_conditional_aggregation(expr_ast, combined_cond)

        return expr_ast
