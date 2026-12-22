from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.compiler.partition_context import PartitionConstraintContext
from semantic_layer.domain.dsl_schema import FilterConditionDSL, OrderByDSL
from semantic_layer.domain.dsl_validator import (
    ResolvedDimensionRef,
    ValidatedFilter,
    _raise_error,
    _resolve_dimension_ref,
    _validate_date_range,
    _validate_filter_value,
)
from semantic_layer.domain.exploratory_dsl import (
    ExploratoryAggregationDSL,
    ExploratoryQueryDSL,
)
from semantic_layer.domain.ir import DomainIR, EntityIR
from semantic_layer.domain.validator import PLATFORM_EXPLORATORY_LIMITS
from semantic_layer.domain.yaml_schema import DimensionDef, MeasureDef

_REQUEST_LIMITS = {
    "max_aggregations": 20,
    "max_dimensions": 20,
    "max_filters": 50,
    "max_aggregation_filters": 20,
    "max_having": 20,
    "max_limit": 5_000,
}
_ADDITIVE_NUMERIC_AGGREGATIONS = frozenset({"sum", "avg"})
_COMPARABLE_AGGREGATIONS = frozenset({"min", "max"})
_COMPARABLE_MEASURE_TYPES = frozenset(
    {"integer", "decimal", "date", "datetime", "timestamptz", "string"}
)


@dataclass(frozen=True, slots=True)
class ResolvedExploratoryField:
    """A root-entity dimension or measure approved for exploratory use."""

    raw: str
    entity: EntityIR
    name: str
    definition: DimensionDef | MeasureDef

    @property
    def data_type(self) -> str:
        return self.definition.type


@dataclass(frozen=True, slots=True)
class ValidatedExploratoryAggregation:
    raw: ExploratoryAggregationDSL
    field: ResolvedExploratoryField | None
    filters: tuple[ValidatedFilter, ...]


@dataclass(frozen=True, slots=True)
class ValidatedExploratoryQuery:
    """Published-IR-backed exploratory request ready for later SQL compilation."""

    raw: ExploratoryQueryDSL
    root_entity: EntityIR
    root_entity_key: str
    aggregations: tuple[ValidatedExploratoryAggregation, ...]
    dimensions: tuple[ResolvedDimensionRef, ...]
    time_spec: ResolvedDimensionRef | None
    where_filters: tuple[ValidatedFilter, ...]
    having: tuple[ValidatedFilter, ...]
    order_by: tuple[OrderByDSL, ...]
    effective_limits: dict[str, int]
    mandatory_filter_names: tuple[str, ...]
    partition_context: PartitionConstraintContext
    mandatory_filter_indices: frozenset[int]
    join_hints: dict[str, str]

    def normalized_filters(self) -> list[dict[str, str]]:
        """Return filter metadata without values, including protected policy literals."""
        return [
            {"field": item.field, "operator": item.operator}
            for item in self.where_filters
        ]


def _effective_limit(domain_ir: DomainIR, name: str) -> int:
    configured = getattr(domain_ir.exploratory_queries, name)
    values = [PLATFORM_EXPLORATORY_LIMITS[name]]
    if name in _REQUEST_LIMITS:
        values.append(_REQUEST_LIMITS[name])
    if configured is not None:
        values.append(configured)
    return min(values)


def _root_field(
    raw: str, root_key: str, root: EntityIR, domain_ir: DomainIR
) -> ResolvedExploratoryField:
    parts = raw.split(".")
    if len(parts) != 2:
        _raise_error(
            "EXPLORATORY_ROOT_FIELD_REQUIRED",
            f"Aggregate field '{raw}' must belong to root entity '{root.name}'.",
        )
    entity_key = domain_ir.resolve_entity_key(parts[0])
    if entity_key != root_key:
        _raise_error(
            "EXPLORATORY_ROOT_FIELD_REQUIRED",
            f"Aggregate field '{raw}' must belong to root entity '{root.name}'.",
        )
    name = parts[1]
    definition = root.measures.get(name) or root.dimensions.get(name)
    if definition is None:
        _raise_error("UNKNOWN_FIELD", f"Unknown root field '{raw}'.")
    if isinstance(definition, DimensionDef) and (
        definition.hidden or definition.sensitivity is not None
    ):
        _raise_error("EXPLORATORY_FIELD_FORBIDDEN", f"Field '{raw}' is not exposed.")
    if isinstance(definition, MeasureDef) and not definition.allow_exploratory:
        _raise_error(
            "EXPLORATORY_MEASURE_FORBIDDEN",
            f"Measure '{raw}' is not enabled for exploratory queries.",
        )
    return ResolvedExploratoryField(raw, root, name, definition)


def _validate_aggregate_field(
    aggregation: ExploratoryAggregationDSL,
    root_key: str,
    root: EntityIR,
    domain_ir: DomainIR,
) -> ResolvedExploratoryField | None:
    if aggregation.field is None:
        return None
    field = _root_field(aggregation.field, root_key, root, domain_ir)
    if aggregation.function in _ADDITIVE_NUMERIC_AGGREGATIONS and (
        not isinstance(field.definition, MeasureDef)
        or field.data_type not in {"integer", "decimal"}
        or field.definition.non_additive
    ):
        _raise_error(
            "EXPLORATORY_NUMERIC_FIELD_REQUIRED",
            f"Aggregation '{aggregation.function}' requires an additive exploratory numeric measure.",
        )
    if aggregation.function in _COMPARABLE_AGGREGATIONS and (
        not isinstance(field.definition, MeasureDef)
        or field.data_type not in _COMPARABLE_MEASURE_TYPES
    ):
        _raise_error(
            "EXPLORATORY_COMPARABLE_FIELD_REQUIRED",
            f"Aggregation '{aggregation.function}' requires an exploratory comparable measure.",
        )
    return field


def _ensure_visible(ref: ResolvedDimensionRef) -> None:
    if ref.dimension.hidden or ref.dimension.sensitivity is not None:
        _raise_error(
            "EXPLORATORY_FIELD_FORBIDDEN",
            f"Field '{ref.dimension_ref}' is not exposed for exploratory queries.",
        )


def _resolve_filter(
    raw: FilterConditionDSL,
    domain_ir: DomainIR,
    anchors: list[str],
) -> ValidatedFilter:
    scope_key = None
    if raw.scope_entity is not None:
        scope_key = domain_ir.resolve_entity_key(raw.scope_entity)
        if scope_key is None:
            _raise_error(
                "UNKNOWN_ENTITY", f"Unknown scope_entity '{raw.scope_entity}'."
            )
    ref = _resolve_dimension_ref(
        raw.field, raw.field, domain_ir, anchors, scope_entity_key=scope_key
    )
    _ensure_visible(ref)
    return ValidatedFilter(
        raw=raw,
        field=raw.field,
        operator=raw.operator,
        value=_validate_filter_value(raw, ref.dimension.type, dimension=ref.dimension),
        target="where",
        dimension_ref=ref,
        scope_entity_key=scope_key,
    )


def _mandatory_filter(
    field: str, operator: str, value: Any, root: EntityIR, root_key: str
) -> ValidatedFilter:
    dimension = root.dimensions.get(field)
    if dimension is None:
        _raise_error(
            "UNKNOWN_FIELD", f"Mandatory policy references unknown dimension '{field}'."
        )
    raw = FilterConditionDSL(
        field=f"{root.name}.{field}", operator=operator, value=value
    )
    ref = ResolvedDimensionRef(
        raw=raw.field,
        dimension_ref=raw.field,
        entity_key=root_key,
        entity=root,
        dimension=dimension,
    )
    return ValidatedFilter(
        raw=raw,
        field=raw.field,
        operator=operator,
        value=_validate_filter_value(raw, dimension.type, dimension=dimension),
        target="where",
        dimension_ref=ref,
    )


def _filter_key(flt: ValidatedFilter) -> tuple[str, str]:
    assert flt.dimension_ref is not None
    return (flt.dimension_ref.entity_key, flt.dimension_ref.dimension.name)


def _conflicts(left: ValidatedFilter, right: ValidatedFilter) -> bool:
    if _filter_key(left) != _filter_key(right):
        return False

    def contains(flt: ValidatedFilter, value: Any) -> bool:
        if flt.operator == "eq":
            return flt.value == value
        if flt.operator == "in":
            return value in flt.value
        if flt.operator == "between":
            return flt.value[0] <= value <= flt.value[1]
        return False

    if "is_null" in {left.operator, right.operator}:
        return {left.operator, right.operator} != {"is_null"}

    if left.operator == "not_in":
        if right.operator == "eq":
            return right.value in left.value
        if right.operator == "in":
            return all(value in left.value for value in right.value)
    if right.operator == "not_in":
        if left.operator == "eq":
            return left.value in right.value
        if left.operator == "in":
            return all(value in right.value for value in left.value)

    if left.operator == "neq" and right.operator == "eq":
        return left.value == right.value
    if left.operator == "eq" and right.operator == "neq":
        return left.value == right.value
    if left.operator == "neq" and right.operator == "in":
        return len(right.value) == 1 and right.value[0] == left.value
    if left.operator == "in" and right.operator == "neq":
        return len(left.value) == 1 and left.value[0] == right.value
    if left.operator == "in" and right.operator == "in":
        return not set(left.value).intersection(right.value)

    ordered_operators = {"gt", "gte", "lt", "lte", "between"}
    if left.operator in ordered_operators and right.operator in ordered_operators:
        def bounds(flt: ValidatedFilter) -> tuple[
            tuple[Any, bool] | None, tuple[Any, bool] | None
        ]:
            if flt.operator == "gt":
                return (flt.value, True), None
            if flt.operator == "gte":
                return (flt.value, False), None
            if flt.operator == "lt":
                return None, (flt.value, True)
            if flt.operator == "lte":
                return None, (flt.value, False)
            return (flt.value[0], False), (flt.value[1], False)

        left_lower, left_upper = bounds(left)
        right_lower, right_upper = bounds(right)
        lower_bounds = [bound for bound in (left_lower, right_lower) if bound]
        upper_bounds = [bound for bound in (left_upper, right_upper) if bound]
        if not lower_bounds or not upper_bounds:
            return False
        lower_value = max(bound[0] for bound in lower_bounds)
        upper_value = min(bound[0] for bound in upper_bounds)
        lower_exclusive = any(
            bound[1] for bound in lower_bounds if bound[0] == lower_value
        )
        upper_exclusive = any(
            bound[1] for bound in upper_bounds if bound[0] == upper_value
        )
        return lower_value > upper_value or (
            lower_value == upper_value and (lower_exclusive or upper_exclusive)
        )
    if left.operator in {"eq", "in", "between"} and right.operator in {
        "eq",
        "in",
        "between",
    }:
        if left.operator == "in" and right.operator == "between":
            return not any(contains(right, value) for value in left.value)
        if right.operator == "in" and left.operator == "between":
            return not any(contains(left, value) for value in right.value)
        if left.operator == "eq":
            return not contains(right, left.value)
        if right.operator == "eq":
            return not contains(left, right.value)
    return False


def _same_filter(left: ValidatedFilter, right: ValidatedFilter) -> bool:
    return (
        _filter_key(left) == _filter_key(right)
        and left.operator == right.operator
        and left.value == right.value
    )


def _assert_join_depth(refs: Iterable[ResolvedDimensionRef], maximum: int) -> None:
    for ref in refs:
        if len(ref.role_path) > maximum:
            _raise_error(
                "EXPLORATORY_JOIN_DEPTH_EXCEEDED",
                f"Reference '{ref.dimension_ref}' exceeds the exploratory join-depth limit.",
            )


class ExploratoryQueryValidator:
    """Authorizes and normalizes exploratory aggregations against published IR only."""

    @classmethod
    def validate(
        cls, dsl: ExploratoryQueryDSL, domain_ir: DomainIR, caller_context: Any
    ) -> ValidatedExploratoryQuery:
        if not bool(getattr(caller_context, "can_execute_exploratory_query", False)):
            _raise_error(
                "EXPLORATORY_CAPABILITY_REQUIRED",
                "Caller cannot execute exploratory queries.",
                http_status=403,
            )
        policy = domain_ir.exploratory_queries
        if not policy.enabled:
            _raise_error(
                "EXPLORATORY_DISABLED",
                "Exploratory queries are disabled for this domain.",
                http_status=403,
            )
        if policy.allowed_roles and not set(
            getattr(caller_context, "roles", ())
        ).intersection(policy.allowed_roles):
            _raise_error(
                "EXPLORATORY_ROLE_FORBIDDEN",
                "Caller lacks an allowed exploratory role.",
                http_status=403,
            )
        if dsl.domain != domain_ir.domain:
            _raise_error(
                "UNKNOWN_DOMAIN",
                f"Query domain '{dsl.domain}' does not match '{domain_ir.domain}'.",
            )
        root_key = domain_ir.resolve_entity_key(dsl.root_entity)
        root = domain_ir.resolve_entity(dsl.root_entity)
        if root_key is None or root is None:
            _raise_error("UNKNOWN_ENTITY", f"Unknown root entity '{dsl.root_entity}'.")
        if root_key != root.name or not root.exploratory.enabled:
            _raise_error(
                "EXPLORATORY_ENTITY_DISABLED",
                f"Entity '{dsl.root_entity}' is not enabled for exploratory queries.",
            )

        limits = {
            name: _effective_limit(domain_ir, name)
            for name in PLATFORM_EXPLORATORY_LIMITS
        }
        counts = {
            "max_aggregations": len(dsl.aggregations),
            "max_dimensions": len(dsl.dimensions),
            "max_filters": len(dsl.filters),
            "max_having": len(dsl.having),
            "max_limit": dsl.limit,
        }
        counts["max_aggregation_filters"] = sum(
            len(item.filters) for item in dsl.aggregations
        )
        for name, count in counts.items():
            if count > limits[name]:
                _raise_error(
                    "EXPLORATORY_LIMIT_EXCEEDED",
                    f"{name} limit is {limits[name]} (got {count}).",
                )

        aggregations = tuple(
            ValidatedExploratoryAggregation(
                item,
                _validate_aggregate_field(item, root_key, root, domain_ir),
                tuple(
                    _resolve_filter(flt, domain_ir, [root_key]) for flt in item.filters
                ),
            )
            for item in dsl.aggregations
        )
        dimensions = tuple(
            _resolve_dimension_ref(item, item, domain_ir, [root_key])
            for item in dsl.dimensions
        )
        for ref in dimensions:
            _ensure_visible(ref)
        time_spec = None
        if dsl.time_dimension is not None:
            time = dsl.time_dimension
            ref = _resolve_dimension_ref(
                time.name,
                time.name,
                domain_ir,
                [root_key],
                granularity=time.granularity,
            )
            _ensure_visible(ref)
            if ref.dimension.type not in {"date", "datetime", "timestamptz"}:
                _raise_error(
                    "INVALID_TIME_DIMENSION",
                    f"time_dimension '{time.name}' must be temporal.",
                )
            time_spec = ResolvedDimensionRef(
                raw=ref.raw,
                dimension_ref=ref.dimension_ref,
                entity_key=ref.entity_key,
                entity=ref.entity,
                dimension=ref.dimension,
                granularity=time.granularity,
                role_path=ref.role_path,
                date_range=_validate_date_range(
                    time.date_range, ref.dimension.type, time.name
                ),
            )
        query_filters = [
            _resolve_filter(flt, domain_ir, [root_key]) for flt in dsl.filters
        ]
        mandatory = [
            _mandatory_filter(item.field, item.operator, item.value, root, root_key)
            for item in root.exploratory.mandatory_filters
        ]
        merged = list(query_filters)
        mandatory_indices: set[int] = set()
        for required in mandatory:
            matching = next(
                (existing for existing in merged if _same_filter(existing, required)),
                None,
            )
            if matching is not None:
                mandatory_indices.add(merged.index(matching))
                continue
            if any(_conflicts(existing, required) for existing in merged):
                _raise_error(
                    "MANDATORY_FILTER_CONFLICT",
                    "Query filter conflicts with a mandatory policy.",
                )
            mandatory_indices.add(len(merged))
            merged.append(required)

        alias_names = [item.raw.alias for item in aggregations]
        aliases = set(alias_names)
        if len(alias_names) != len(aliases):
            _raise_error(
                "EXPLORATORY_OUTPUT_NAME_COLLISION",
                "Projected output names must be unique.",
            )
        having: list[ValidatedFilter] = []
        for item in dsl.having:
            if item.field not in aliases:
                _raise_error(
                    "EXPLORATORY_HAVING_ALIAS_REQUIRED",
                    "HAVING fields must be aggregation aliases.",
                )
            having.append(
                ValidatedFilter(
                    raw=item,
                    field=item.field,
                    operator=item.operator,
                    value=_validate_filter_value(item, "decimal"),
                    target="having",
                )
            )
        output_names = [ref.dimension.name for ref in dimensions]
        if time_spec is not None and time_spec.granularity != "none":
            output_names.append(time_spec.dimension.name)
        if len(output_names) != len(set(output_names)) or aliases.intersection(
            output_names
        ):
            _raise_error(
                "EXPLORATORY_OUTPUT_NAME_COLLISION",
                "Projected output names must be unique.",
            )
        allowed_order_by_fields = aliases | set(output_names)
        for item in dsl.order_by:
            if item.field not in allowed_order_by_fields:
                _raise_error(
                    "EXPLORATORY_ORDER_OUTPUT_REQUIRED",
                    "order_by fields must be projected dimensions or aggregation aliases.",
                )
        validated_join_hints = JoinPathPlanner.validate_join_hints(
            root_key, dsl.join_hints, domain_ir
        )
        resolved_refs: Sequence[ResolvedDimensionRef] = [
            *dimensions,
            *(flt.dimension_ref for flt in merged if flt.dimension_ref is not None),
            *(
                flt.dimension_ref
                for agg in aggregations
                for flt in agg.filters
                if flt.dimension_ref is not None
            ),
        ]
        if time_spec is not None:
            resolved_refs = [*resolved_refs, time_spec]
        _assert_join_depth(resolved_refs, limits["max_join_depth"])
        context_source = SimpleNamespace(time_spec=time_spec, where_filters=merged)
        return ValidatedExploratoryQuery(
            dsl,
            root,
            root_key,
            aggregations,
            dimensions,
            time_spec,
            tuple(merged),
            tuple(having),
            tuple(dsl.order_by),
            limits,
            tuple(item.name for item in root.exploratory.mandatory_filters),
            PartitionConstraintContext.from_validated_dsl(
                context_source,
                caller_context=caller_context,
                max_range_days=limits["max_range_days"],
            ),
            frozenset(mandatory_indices),
            validated_join_hints,
        )
