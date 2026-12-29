from __future__ import annotations

import difflib
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from semantic_layer.auth.cls import evaluate_cls_access, resolve_cls_policy
from semantic_layer.auth.context import CallerContext
from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    FilterConditionDSL,
    FilterOperator,
    SelfHealingError,
    SemanticQueryDSL,
)
from semantic_layer.domain.ir import DomainIR, EdgeIR, EntityIR, MetricIR
from semantic_layer.domain.yaml_schema import DimensionDef, FieldDataType

_SECONDARY_GRANULARITIES = frozenset({"hour", "day", "week", "month", "quarter", "year"})
_TEMPORAL_TYPES = frozenset({"date", "datetime", "timestamptz"})
_GRAIN_SAFE_CARDINALITIES = frozenset({"one_to_one", "many_to_one"})
_ENUM_ELIGIBLE_OPERATORS = frozenset({"eq", "neq", "in", "not_in"})
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$")
_INT_STR_RE = re.compile(r"^[+-]?\d+$")


@dataclass(frozen=True, slots=True)
class ResolvedDimensionRef:
    """Resolved dimension reference with canonical entity, role path, and granularity."""

    raw: str
    dimension_ref: str
    entity_key: str
    entity: EntityIR
    dimension: DimensionDef
    granularity: str | None = None
    role_path: tuple[EdgeIR, ...] = ()
    date_range: tuple[str, str] | None = None

    @property
    def dimension_name(self) -> str:
        return self.dimension.name

    @property
    def is_role_qualified(self) -> bool:
        return bool(self.role_path)


@dataclass(frozen=True, slots=True)
class ValidatedFilter:
    """Validated and enum-normalized filter routed to WHERE or HAVING."""

    raw: FilterConditionDSL
    field: str
    operator: FilterOperator
    value: Any
    target: Literal["where", "having"]
    dimension_ref: ResolvedDimensionRef | None = None
    metric: MetricIR | None = None
    scope_entity_key: str | None = None


@dataclass(frozen=True, slots=True)
class ValidatedDSL:
    """Validated semantic query ready for join path planning and SQL compilation."""

    raw: SemanticQueryDSL
    resolved_metrics: dict[str, MetricIR]
    resolved_dimensions: dict[str, ResolvedDimensionRef]
    where_filters: list[ValidatedFilter]
    having_filters: list[ValidatedFilter]
    time_spec: ResolvedDimensionRef | None = None


def _raise_error(
    error_code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
    suggested_fix: str = "",
    http_status: int = 422,
    retryable_by_agent: bool = True,
) -> None:
    raise DSLValidationError(
        SelfHealingError(
            error_code=error_code,
            http_status=http_status,
            retryable_by_agent=retryable_by_agent,
            message=message,
            details=details or {},
            suggested_fix=suggested_fix,
        )
    )


def _suggest_matches(query: str, candidates: Iterable[str], limit: int = 3) -> list[str]:
    unique_candidates = list(dict.fromkeys(candidates))
    if not unique_candidates:
        return []

    query_lower = query.strip().casefold()
    query_leaf = query_lower.rsplit(".", 1)[-1]
    scored: list[tuple[float, str]] = []

    close = set(difflib.get_close_matches(query, unique_candidates, n=limit * 2, cutoff=0.45))
    for cand in unique_candidates:
        cand_lower = cand.casefold()
        cand_leaf = cand_lower.rsplit(".", 1)[-1]
        full_ratio = difflib.SequenceMatcher(None, query_lower, cand_lower).ratio()
        leaf_ratio = difflib.SequenceMatcher(None, query_leaf, cand_leaf).ratio()
        bonus = 0.0
        if query_lower and (query_lower in cand_lower or cand_lower in query_lower):
            bonus += 0.35
        if query_leaf and (query_leaf in cand_leaf or cand_leaf in query_leaf):
            bonus += 0.25
        if cand in close:
            bonus += 0.15
        score = max(full_ratio, leaf_ratio * 0.9) + bonus
        if score >= 0.45 or bonus > 0:
            scored.append((score, cand))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [cand for _, cand in scored[:limit]]


def _metric_candidates(domain_ir: DomainIR) -> list[str]:
    candidates = list(domain_ir.metrics.keys())
    reverse_aliases: dict[str, list[str]] = {}
    for alias, target_domain in domain_ir.imports.items():
        reverse_aliases.setdefault(target_domain, []).append(alias)

    for key in domain_ir.imported_metrics:
        candidates.append(key)
        imp_domain, sym = key.split(".", 1)
        for alias in reverse_aliases.get(imp_domain, ()):
            if alias != imp_domain:
                candidates.append(f"{alias}.{sym}")
    return candidates


def _dimension_candidates(domain_ir: DomainIR, anchor_entities: list[str]) -> list[str]:
    candidates: list[str] = []
    reverse_aliases: dict[str, list[str]] = {}
    for alias, target_domain in domain_ir.imports.items():
        reverse_aliases.setdefault(target_domain, []).append(alias)

    for ent_name, ent in domain_ir.entities.items():
        for dim_name, dim in ent.dimensions.items():
            if not dim.hidden:
                candidates.append(f"{ent_name}.{dim_name}")

    for ent_key, ent in domain_ir.imported_entities.items():
        imp_domain, ent_name = ent_key.split(".", 1)
        for dim_name, dim in ent.dimensions.items():
            if not dim.hidden:
                candidates.append(f"{ent_key}.{dim_name}")
                for alias in reverse_aliases.get(imp_domain, ()):
                    if alias != imp_domain:
                        candidates.append(f"{alias}.{ent_name}.{dim_name}")

    for anchor in anchor_entities:
        for edge in domain_ir.edges_from(anchor):
            if edge.is_reverse or edge.cardinality not in _GRAIN_SAFE_CARDINALITIES:
                continue
            target_ent = domain_ir.resolve_entity(edge.target_entity)
            if target_ent is None:
                continue
            for dim_name, dim in target_ent.dimensions.items():
                if not dim.hidden:
                    candidates.append(f"{edge.name}.{dim_name}")

    return candidates


def _collect_anchor_entities(
    resolved_metrics: dict[str, MetricIR], domain_ir: DomainIR
) -> list[str]:
    anchors: list[str] = []
    seen_metrics: set[str] = set()

    def _visit(metric: MetricIR) -> None:
        key = f"{metric.domain}.{metric.name}"
        if key in seen_metrics:
            return
        seen_metrics.add(key)
        if metric.entity:
            ent_key = domain_ir.resolve_entity_key(metric.entity) or metric.entity
            if ent_key not in anchors:
                anchors.append(ent_key)
        if metric.base_metric:
            base = domain_ir.resolve_metric(metric.base_metric)
            if base is not None:
                _visit(base)

    for metric in resolved_metrics.values():
        _visit(metric)
    return anchors


def _follow_role_chain(
    start_key: str,
    roles: list[str],
    dim_name: str,
    domain_ir: DomainIR,
) -> tuple[ResolvedDimensionRef | None, EdgeIR | None]:
    """Attempt to walk a role chain from start_key.

    Returns (resolved_ref, unsafe_edge). If unsafe_edge is set, the named chain
    matched but violated grain-safety (not 1:1 or N:1).
    """
    current_key = start_key
    traversed: list[EdgeIR] = []

    for role in roles:
        matching_edges = [
            edge
            for edge in domain_ir.edges_from(current_key)
            if not edge.is_reverse and edge.name == role
        ]
        if not matching_edges:
            return None, None
        edge = matching_edges[0]
        if edge.cardinality not in _GRAIN_SAFE_CARDINALITIES:
            return None, edge
        traversed.append(edge)
        current_key = edge.target_entity

    target_ent = domain_ir.resolve_entity(current_key)
    if target_ent is None or dim_name not in target_ent.dimensions:
        return None, None

    return (
        ResolvedDimensionRef(
            raw="",
            dimension_ref="",
            entity_key=current_key,
            entity=target_ent,
            dimension=target_ent.dimensions[dim_name],
            role_path=tuple(traversed),
        ),
        None,
    )


def _resolve_dimension_ref(
    raw: str,
    dim_ref: str,
    domain_ir: DomainIR,
    anchor_entities: list[str],
    *,
    granularity: str | None = None,
    scope_entity_key: str | None = None,
) -> ResolvedDimensionRef:
    parts = dim_ref.split(".")
    if len(parts) < 2 or any(not part for part in parts):
        matches = _suggest_matches(dim_ref, _dimension_candidates(domain_ir, anchor_entities))
        _raise_error(
            "UNKNOWN_DIMENSION",
            f"Unknown dimension '{dim_ref}' in domain '{domain_ir.domain}'.",
            details={"dimension": dim_ref, "suggested_matches": matches},
            suggested_fix=(
                f"Did you mean: {', '.join(matches)}?"
                if matches
                else "Use '<entity>.<dim>' or '<role>.<dim>' from get_model_details."
            ),
        )

    # 1. Direct <entity>.<dim> or <domain|alias>.<entity>.<dim>
    if len(parts) in (2, 3):
        ent_ref = parts[0] if len(parts) == 2 else f"{parts[0]}.{parts[1]}"
        dim_name = parts[-1]
        ent_key = domain_ir.resolve_entity_key(ent_ref)
        if ent_key is not None:
            ent = domain_ir.resolve_entity(ent_key)
            if ent is not None and dim_name in ent.dimensions:
                return ResolvedDimensionRef(
                    raw=raw,
                    dimension_ref=dim_ref,
                    entity_key=ent_key,
                    entity=ent,
                    dimension=ent.dimensions[dim_name],
                    granularity=granularity,
                )

    # 2. Explicit role path <role1>[.<role2>...].<dim> or <entity>.<role1>....<dim>
    unsafe_edge: EdgeIR | None = None
    candidates: list[ResolvedDimensionRef] = []

    search_starts: list[str] = []
    if scope_entity_key is not None:
        search_starts = [scope_entity_key]
    elif anchor_entities:
        search_starts = anchor_entities

    roles = parts[:-1]
    dim_name = parts[-1]

    for start in search_starts:
        resolved, bad_edge = _follow_role_chain(start, roles, dim_name, domain_ir)
        if bad_edge is not None and unsafe_edge is None:
            unsafe_edge = bad_edge
        if resolved is not None:
            candidates.append(resolved)

    if not candidates and unsafe_edge is None and scope_entity_key is None:
        fallback_starts = [k for k in domain_ir.entities if k not in search_starts]
        for start in fallback_starts:
            resolved, bad_edge = _follow_role_chain(start, roles, dim_name, domain_ir)
            if bad_edge is not None and unsafe_edge is None:
                unsafe_edge = bad_edge
            if resolved is not None:
                candidates.append(resolved)

    # Support optional leading entity prefix <entity>.<role>.<dim>
    if not candidates and len(parts) >= 3:
        lead_key = domain_ir.resolve_entity_key(parts[0])
        if lead_key is not None:
            resolved, bad_edge = _follow_role_chain(lead_key, parts[1:-1], dim_name, domain_ir)
            if bad_edge is not None and unsafe_edge is None:
                unsafe_edge = bad_edge
            if resolved is not None:
                candidates.append(resolved)

    if unsafe_edge is not None and not candidates:
        _raise_error(
            "UNREACHABLE_DIMENSION",
            (
                f"Dimension '{dim_ref}' traverses non-grain-safe relationship "
                f"'{unsafe_edge.name}' ({unsafe_edge.cardinality})."
            ),
            details={
                "dimension": dim_ref,
                "relationship": unsafe_edge.name,
                "cardinality": unsafe_edge.cardinality,
            },
            suggested_fix="Only one_to_one and many_to_one relationships may be traversed.",
        )

    if len(candidates) == 1:
        chosen = candidates[0]
        return ResolvedDimensionRef(
            raw=raw,
            dimension_ref=dim_ref,
            entity_key=chosen.entity_key,
            entity=chosen.entity,
            dimension=chosen.dimension,
            granularity=granularity,
            role_path=chosen.role_path,
        )

    if len(candidates) > 1:
        distinct_targets = {(c.entity_key, tuple(e.name for e in c.role_path)) for c in candidates}
        if len(distinct_targets) == 1:
            chosen = candidates[0]
            return ResolvedDimensionRef(
                raw=raw,
                dimension_ref=dim_ref,
                entity_key=chosen.entity_key,
                entity=chosen.entity,
                dimension=chosen.dimension,
                granularity=granularity,
                role_path=chosen.role_path,
            )
        _raise_error(
            "AMBIGUOUS_JOIN_PATH",
            f"Role-qualified dimension '{dim_ref}' matches multiple entities.",
            details={"dimension": dim_ref},
            suggested_fix="Prefix the dimension with its source entity or specify scope_entity.",
        )

    matches = _suggest_matches(dim_ref, _dimension_candidates(domain_ir, anchor_entities))
    _raise_error(
        "UNKNOWN_DIMENSION",
        f"Unknown dimension '{dim_ref}' in domain '{domain_ir.domain}'.",
        details={"dimension": dim_ref, "suggested_matches": matches},
        suggested_fix=(
            f"Did you mean: {', '.join(matches)}?"
            if matches
            else "Call get_model_details to inspect available dimensions and relationships."
        ),
    )
    raise AssertionError("unreachable")


def _normalize_enum_scalar(
    value: Any,
    dimension: DimensionDef,
    field_name: str,
) -> Any:
    if not isinstance(value, str) or not dimension.enum_mapping:
        return value

    alias_to_codes: dict[str, list[str]] = {}
    code_lookup: dict[str, str] = {}
    for code, aliases in dimension.enum_mapping.items():
        code_lookup[code.strip().casefold()] = code
        for alias in aliases:
            key = alias.strip().casefold()
            codes = alias_to_codes.setdefault(key, [])
            if code not in codes:
                codes.append(code)

    norm_key = value.strip().casefold()
    matched_codes = alias_to_codes.get(norm_key, [])
    if len(matched_codes) > 1:
        _raise_error(
            "AMBIGUOUS_ENUM_ALIAS",
            (
                f"Enum alias '{value}' on '{field_name}' matches multiple codes: "
                f"{', '.join(matched_codes)}."
            ),
            details={
                "field": field_name,
                "alias": value,
                "candidates": [
                    {"code": c, "aliases": dimension.enum_mapping[c]} for c in matched_codes
                ],
            },
            suggested_fix=f"Use one of the physical codes: {', '.join(matched_codes)}.",
        )
    if len(matched_codes) == 1:
        return matched_codes[0]
    if norm_key in code_lookup:
        return code_lookup[norm_key]
    return value


def _parse_temporal_literal(value: Any, data_type: FieldDataType, field_name: str) -> date | datetime:
    if not isinstance(value, str):
        _raise_error(
            "INVALID_FILTER_VALUE",
            f"Temporal filter on '{field_name}' expects an ISO-8601 string literal.",
            details={"field": field_name, "value": value, "expected_type": data_type},
            suggested_fix="Provide an ISO date like '2026-01-01'.",
        )
    text = value.strip()
    if data_type == "date":
        if not _ISO_DATE_RE.match(text):
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Malformed date literal '{value}' on '{field_name}'.",
                details={"field": field_name, "value": value, "expected_type": "date"},
                suggested_fix="Use YYYY-MM-DD format.",
            )
        try:
            return date.fromisoformat(text)
        except ValueError:
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Invalid calendar date '{value}' on '{field_name}'.",
                details={"field": field_name, "value": value, "expected_type": "date"},
                suggested_fix="Use a valid calendar date in YYYY-MM-DD format.",
            )

    if _ISO_DATE_RE.match(text):
        try:
            parsed_date = date.fromisoformat(text)
            return datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)
        except ValueError:
            pass
    elif _ISO_DATETIME_RE.match(text):
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass

    _raise_error(
        "INVALID_FILTER_VALUE",
        f"Invalid datetime literal '{value}' on '{field_name}'.",
        details={"field": field_name, "value": value, "expected_type": data_type},
        suggested_fix="Use YYYY-MM-DD or ISO-8601 timestamp format.",
    )
    raise AssertionError("unreachable")


def _validate_typed_scalar(
    value: Any,
    data_type: Literal["date", "datetime", "timestamptz", "string", "integer", "decimal", "boolean"],
    field_name: str,
) -> tuple[Any, Any]:
    """Validate scalar literal and return (normalized_value, comparable_key)."""
    if data_type == "integer":
        if isinstance(value, bool):
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Boolean value is not valid for integer field '{field_name}'.",
                details={"field": field_name, "value": value},
                suggested_fix="Provide an integer literal.",
            )
        if isinstance(value, int):
            return value, value
        if isinstance(value, str) and _INT_STR_RE.match(value.strip()):
            parsed = int(value.strip())
            return parsed, parsed
        _raise_error(
            "INVALID_FILTER_VALUE",
            f"Malformed integer literal '{value}' on '{field_name}'.",
            details={"field": field_name, "value": value, "expected_type": "integer"},
            suggested_fix="Provide a valid integer value.",
        )

    if data_type == "decimal":
        if isinstance(value, bool):
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Boolean value is not valid for numeric field '{field_name}'.",
                details={"field": field_name, "value": value},
                suggested_fix="Provide a numeric literal.",
            )
        if isinstance(value, (int, float)):
            if not math.isfinite(float(value)):
                _raise_error(
                    "INVALID_FILTER_VALUE",
                    f"Non-finite numeric literal '{value}' on '{field_name}'.",
                    details={"field": field_name, "value": value},
                )
            return value, Decimal(str(value))
        if isinstance(value, Decimal):
            if not value.is_finite():
                _raise_error(
                    "INVALID_FILTER_VALUE",
                    f"Non-finite numeric literal '{value}' on '{field_name}'.",
                    details={"field": field_name, "value": str(value)},
                )
            return value, value
        if isinstance(value, str):
            try:
                dec = Decimal(value.strip())
            except InvalidOperation:
                dec = None
            if dec is not None and dec.is_finite():
                return value.strip(), dec
        _raise_error(
            "INVALID_FILTER_VALUE",
            f"Malformed numeric literal '{value}' on '{field_name}'.",
            details={"field": field_name, "value": value, "expected_type": "decimal"},
            suggested_fix="Provide a valid numeric value.",
        )

    if data_type in _TEMPORAL_TYPES:
        parsed_dt = _parse_temporal_literal(value, data_type, field_name)
        return value.strip(), parsed_dt

    if data_type == "boolean":
        if not isinstance(value, bool):
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Malformed boolean literal '{value}' on '{field_name}'.",
                details={"field": field_name, "value": value, "expected_type": "boolean"},
                suggested_fix="Provide true or false.",
            )
        return value, value

    if not isinstance(value, str):
        _raise_error(
            "INVALID_FILTER_VALUE",
            f"Expected string literal on '{field_name}', got {type(value).__name__}.",
            details={"field": field_name, "value": value, "expected_type": "string"},
            suggested_fix="Provide a string literal.",
        )
    return value, value


def _validate_filter_value(
    flt: FilterConditionDSL,
    data_type: Literal["date", "datetime", "timestamptz", "string", "integer", "decimal", "boolean"],
    *,
    dimension: DimensionDef | None = None,
) -> Any:
    op = flt.operator
    val = flt.value

    if op in {"is_null", "is_not_null"}:
        if val is not None:
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator '{op}' on '{flt.field}' forbids a non-null 'value'.",
                details={"field": flt.field, "operator": op, "value": val},
                suggested_fix="Omit 'value' or set it to null.",
            )
        return None

    if op == "like":
        if data_type != "string":
            _raise_error(
                "INVALID_FILTER_OPERATOR",
                f"Operator 'like' is only valid on string fields, not '{data_type}'.",
                details={"field": flt.field, "operator": op, "field_type": data_type},
                suggested_fix="Use 'eq', 'neq', 'in', or range operators instead.",
            )
        if not isinstance(val, str):
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator 'like' on '{flt.field}' requires a string pattern.",
                details={"field": flt.field, "value": val},
            )
        return val

    if op in {"in", "not_in"}:
        if not isinstance(val, (list, tuple)):
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator '{op}' on '{flt.field}' requires an array value.",
                details={"field": flt.field, "operator": op},
                suggested_fix="Provide a non-empty list of literals.",
            )
        if len(val) == 0 or len(val) > 500:
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator '{op}' on '{flt.field}' requires 1..500 items (got {len(val)}).",
                details={"field": flt.field, "operator": op, "count": len(val)},
                suggested_fix="Provide between 1 and 500 elements.",
            )
        normalized_items: list[Any] = []
        for item in val:
            if item is None:
                _raise_error(
                    "INVALID_FILTER_VALUE",
                    f"Operator '{op}' on '{flt.field}' cannot contain null elements.",
                    details={"field": flt.field, "operator": op},
                )
            candidate = (
                _normalize_enum_scalar(item, dimension, flt.field)
                if dimension is not None
                else item
            )
            typed_item, _ = _validate_typed_scalar(candidate, data_type, flt.field)
            normalized_items.append(typed_item)
        return normalized_items

    if op == "between":
        if data_type == "boolean":
            _raise_error(
                "INVALID_FILTER_OPERATOR",
                f"Operator 'between' is not valid on boolean field '{flt.field}'.",
                details={"field": flt.field, "operator": op},
            )
        if not isinstance(val, (list, tuple)) or len(val) != 2:
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator 'between' on '{flt.field}' requires a 2-element [low, high] array.",
                details={"field": flt.field, "operator": op, "value": val},
                suggested_fix="Provide exactly two bounds: [low, high].",
            )
        if val[0] is None or val[1] is None:
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator 'between' bounds on '{flt.field}' cannot be null.",
                details={"field": flt.field, "value": val},
            )
        low_val, low_cmp = _validate_typed_scalar(val[0], data_type, flt.field)
        high_val, high_cmp = _validate_typed_scalar(val[1], data_type, flt.field)
        if low_cmp > high_cmp:
            _raise_error(
                "INVALID_FILTER_VALUE",
                f"Operator 'between' lower bound exceeds upper bound on '{flt.field}'.",
                details={"field": flt.field, "value": val},
                suggested_fix="Ensure the first bound is <= the second bound.",
            )
        return [low_val, high_val]

    if op in {"gt", "gte", "lt", "lte"} and data_type == "boolean":
        _raise_error(
            "INVALID_FILTER_OPERATOR",
            f"Comparison operator '{op}' is not valid on boolean field '{flt.field}'.",
            details={"field": flt.field, "operator": op},
        )

    if val is None or isinstance(val, (list, tuple, dict)):
        _raise_error(
            "INVALID_FILTER_VALUE",
            f"Operator '{op}' on '{flt.field}' requires a non-null scalar value.",
            details={"field": flt.field, "operator": op, "value": val},
        )

    candidate = (
        _normalize_enum_scalar(val, dimension, flt.field)
        if (dimension is not None and op in _ENUM_ELIGIBLE_OPERATORS)
        else val
    )
    typed_val, _ = _validate_typed_scalar(candidate, data_type, flt.field)
    return typed_val


def _validate_date_range(
    date_range: list[str] | None,
    data_type: FieldDataType,
    field_name: str,
) -> tuple[str, str] | None:
    if date_range is None:
        return None
    start_dt = _parse_temporal_literal(date_range[0], data_type, field_name)
    end_dt = _parse_temporal_literal(date_range[1], data_type, field_name)

    start_cmp = start_dt.date() if isinstance(start_dt, datetime) else start_dt
    end_cmp = end_dt.date() if isinstance(end_dt, datetime) else end_dt
    if start_cmp > end_cmp:
        _raise_error(
            "INVALID_DATE_RANGE",
            f"time_dimension.date_range start '{date_range[0]}' is after end '{date_range[1]}'.",
            details={"field": field_name, "date_range": date_range},
            suggested_fix="Ensure date_range[0] <= date_range[1].",
        )
    return (date_range[0].strip(), date_range[1].strip())


class DSLValidator:
    """Validates SemanticQueryDSL against a compiled DomainIR (FR-301)."""

    @classmethod
    def validate(
        cls,
        dsl: SemanticQueryDSL,
        domain_ir: DomainIR,
        *,
        caller: CallerContext | None = None,
    ) -> ValidatedDSL:
        """Validate metrics, dimensions, enum aliases, operators, filters, and sorting."""
        if dsl.domain is not None and dsl.domain != domain_ir.domain:
            _raise_error(
                "UNKNOWN_DOMAIN",
                f"Query domain '{dsl.domain}' does not match loaded domain '{domain_ir.domain}'.",
                details={"requested_domain": dsl.domain, "loaded_domain": domain_ir.domain},
                suggested_fix=f"Set domain to '{domain_ir.domain}' or omit it.",
            )

        # 1. Resolve metrics
        resolved_metrics: dict[str, MetricIR] = {}
        metric_candidates = _metric_candidates(domain_ir)
        for metric_name in dsl.metrics:
            metric = domain_ir.resolve_metric(metric_name)
            if metric is None:
                matches = _suggest_matches(metric_name, metric_candidates)
                _raise_error(
                    "UNKNOWN_METRIC",
                    f"Unknown metric '{metric_name}' in domain '{domain_ir.domain}'.",
                    details={"metric": metric_name, "suggested_matches": matches},
                    suggested_fix=(
                        f"Did you mean: {', '.join(matches)}?"
                        if matches
                        else "Call get_model_details to inspect available metrics."
                    ),
                )
            resolved_metrics[metric_name] = metric

        anchor_entities = _collect_anchor_entities(resolved_metrics, domain_ir)

        # 2. Resolve dimensions and optional :<granularity> suffixes
        resolved_dimensions: dict[str, ResolvedDimensionRef] = {}
        for dim_entry in dsl.dimensions:
            granularity: str | None = None
            dim_ref = dim_entry
            if ":" in dim_entry:
                dim_ref, granularity = dim_entry.rsplit(":", 1)
                if granularity not in _SECONDARY_GRANULARITIES:
                    _raise_error(
                        "INVALID_TIME_GRANULARITY",
                        (
                            f"Unsupported granularity '{granularity}' on dimension '{dim_entry}'."
                        ),
                        details={
                            "dimension": dim_entry,
                            "granularity": granularity,
                            "allowed": sorted(_SECONDARY_GRANULARITIES),
                        },
                        suggested_fix=(
                            "Use one of: hour, day, week, month, quarter, year."
                        ),
                    )

            resolved_dim = _resolve_dimension_ref(
                dim_entry,
                dim_ref,
                domain_ir,
                anchor_entities,
                granularity=granularity,
            )
            if granularity is not None and resolved_dim.dimension.type not in _TEMPORAL_TYPES:
                _raise_error(
                    "INVALID_DIMENSION_GRANULARITY",
                    (
                        f"Granularity suffix ':{granularity}' is only allowed on temporal "
                        f"dimensions, not '{resolved_dim.dimension.type}' ({dim_ref})."
                    ),
                    details={
                        "dimension": dim_entry,
                        "field_type": resolved_dim.dimension.type,
                    },
                    suggested_fix=f"Remove ':{granularity}' from '{dim_entry}'.",
                )
            if caller is not None:
                action, _ = evaluate_cls_access(
                    caller,
                    sensitivity=resolved_dim.dimension.sensitivity,
                    cls_policy=resolved_dim.dimension.cls_policy,
                )
                if action == "deny":
                    _raise_error(
                        "FIELD_ACCESS_DENIED",
                        f"Access to dimension '{dim_entry}' is denied by column-level security.",
                        http_status=403,
                        retryable_by_agent=False,
                        suggested_fix="Remove the restricted dimension from the query.",
                    )
                if action == "mask":
                    policy = resolve_cls_policy(
                        sensitivity=resolved_dim.dimension.sensitivity,
                        cls_policy=resolved_dim.dimension.cls_policy,
                    )
                    if policy and not policy["allow_group_by"]:
                        _raise_error(
                            "CLS_GROUP_BY_DENIED",
                            f"Grouping by masked dimension '{dim_entry}' is not permitted for your role.",
                            http_status=403,
                            retryable_by_agent=False,
                            suggested_fix="Remove the sensitive dimension or request unmasked role access.",
                        )
            resolved_dimensions[dim_entry] = resolved_dim

        # 3. Validate time_dimension
        time_spec: ResolvedDimensionRef | None = None
        if dsl.time_dimension is not None:
            td = dsl.time_dimension
            resolved_td = _resolve_dimension_ref(
                td.name,
                td.name,
                domain_ir,
                anchor_entities,
                granularity=td.granularity,
            )
            if resolved_td.dimension.type not in _TEMPORAL_TYPES:
                _raise_error(
                    "INVALID_TIME_DIMENSION",
                    (
                        f"time_dimension '{td.name}' must be a temporal field, "
                        f"not '{resolved_td.dimension.type}'."
                    ),
                    details={"field": td.name, "field_type": resolved_td.dimension.type},
                    suggested_fix="Choose a date, datetime, or timestamptz dimension.",
                )
            validated_range = _validate_date_range(
                td.date_range, resolved_td.dimension.type, td.name
            )
            time_spec = ResolvedDimensionRef(
                raw=resolved_td.raw,
                dimension_ref=resolved_td.dimension_ref,
                entity_key=resolved_td.entity_key,
                entity=resolved_td.entity,
                dimension=resolved_td.dimension,
                granularity=td.granularity,
                role_path=resolved_td.role_path,
                date_range=validated_range,
            )

        # 4. Validate filters (metric HAVING routing vs dimension WHERE + enum normalization)
        where_filters: list[ValidatedFilter] = []
        having_filters: list[ValidatedFilter] = []
        for flt in dsl.filters:
            if flt.field in resolved_metrics:
                if flt.scope_entity is not None:
                    _raise_error(
                        "INVALID_FILTER",
                        f"scope_entity is not allowed on metric filter '{flt.field}'.",
                        details={"field": flt.field, "scope_entity": flt.scope_entity},
                        suggested_fix="Remove 'scope_entity' from the metric filter.",
                    )
                if flt.operator == "like":
                    _raise_error(
                        "INVALID_FILTER_OPERATOR",
                        f"Operator 'like' is not allowed on metric filter '{flt.field}'.",
                        details={"field": flt.field, "operator": flt.operator},
                        suggested_fix="Use numeric comparison operators (eq, gt, gte, lt, lte, between, in).",
                    )
                normalized_val = _validate_filter_value(flt, "decimal")
                having_filters.append(
                    ValidatedFilter(
                        raw=flt,
                        field=flt.field,
                        operator=flt.operator,
                        value=normalized_val,
                        target="having",
                        metric=resolved_metrics[flt.field],
                    )
                )
                continue

            # Reject filtering on an unrequested metric before falling back to dimension error
            known_metric = domain_ir.resolve_metric(flt.field)
            if known_metric is not None:
                _raise_error(
                    "INVALID_FILTER",
                    f"Metric '{flt.field}' must be included in 'metrics' to filter on it.",
                    details={"field": flt.field, "requested_metrics": dsl.metrics},
                    suggested_fix=f"Add '{flt.field}' to 'metrics'.",
                )

            scope_entity_key: str | None = None
            if flt.scope_entity is not None:
                scope_entity_key = domain_ir.resolve_entity_key(flt.scope_entity)
                if scope_entity_key is None:
                    _raise_error(
                        "UNKNOWN_ENTITY",
                        f"Unknown scope_entity '{flt.scope_entity}' on filter '{flt.field}'.",
                        details={"field": flt.field, "scope_entity": flt.scope_entity},
                        suggested_fix="Provide a valid entity name in 'scope_entity'.",
                    )

            dim_ref_obj = _resolve_dimension_ref(
                flt.field,
                flt.field,
                domain_ir,
                anchor_entities,
                scope_entity_key=scope_entity_key,
            )
            if caller is not None:
                action, _ = evaluate_cls_access(
                    caller,
                    sensitivity=dim_ref_obj.dimension.sensitivity,
                    cls_policy=dim_ref_obj.dimension.cls_policy,
                )
                if action == "deny":
                    _raise_error(
                        "FIELD_ACCESS_DENIED",
                        f"Filtering on dimension '{flt.field}' is denied by column-level security.",
                        http_status=403,
                        retryable_by_agent=False,
                        suggested_fix="Remove the restricted filter from the query.",
                    )
                if action == "mask":
                    policy = resolve_cls_policy(
                        sensitivity=dim_ref_obj.dimension.sensitivity,
                        cls_policy=dim_ref_obj.dimension.cls_policy,
                    )
                    if policy and not policy["allow_filter"]:
                        _raise_error(
                            "CLS_FILTER_DENIED",
                            f"Filtering on masked dimension '{flt.field}' is not permitted to prevent value inference.",
                            http_status=403,
                            retryable_by_agent=False,
                            suggested_fix="Remove the filter on the sensitive dimension or request unmasked role access.",
                        )
            normalized_val = _validate_filter_value(
                flt,
                dim_ref_obj.dimension.type,
                dimension=dim_ref_obj.dimension,
            )
            where_filters.append(
                ValidatedFilter(
                    raw=flt,
                    field=flt.field,
                    operator=flt.operator,
                    value=normalized_val,
                    target="where",
                    dimension_ref=dim_ref_obj,
                    scope_entity_key=scope_entity_key,
                )
            )

        # 5. Validate order_by fields
        orderable_fields = set(dsl.metrics) | set(dsl.dimensions)
        if dsl.time_dimension is not None and dsl.time_dimension.granularity != "none":
            orderable_fields.add(dsl.time_dimension.name)

        for order_item in dsl.order_by:
            if order_item.field not in orderable_fields:
                _raise_error(
                    "INVALID_ORDER_BY",
                    (
                        f"order_by field '{order_item.field}' is not projected in metrics, "
                        f"dimensions, or an active time_dimension."
                    ),
                    details={
                        "field": order_item.field,
                        "orderable_fields": sorted(orderable_fields),
                    },
                    suggested_fix=(
                        "Order only by a requested metric, dimension, or time_dimension "
                        "with granularity != 'none'."
                    ),
                )

        return ValidatedDSL(
            raw=dsl,
            resolved_metrics=resolved_metrics,
            resolved_dimensions=resolved_dimensions,
            where_filters=where_filters,
            having_filters=having_filters,
            time_spec=time_spec,
        )
