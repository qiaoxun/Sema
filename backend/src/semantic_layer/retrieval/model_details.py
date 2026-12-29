from __future__ import annotations

import difflib
from collections import deque
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from semantic_layer.auth.cls import evaluate_cls_access
from semantic_layer.auth.context import CallerContext
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError
from semantic_layer.domain.ir import DomainIR, EdgeIR, EntityIR, MetricIR
from semantic_layer.domain.validator import PLATFORM_EXPLORATORY_LIMITS
from semantic_layer.domain.yaml_schema import DimensionDef
from semantic_layer.retrieval.models import (
    DimensionDetailModel,
    DomainSummaryModel,
    EntityDetailModel,
    EnumPreviewItem,
    ExploratoryDimensionCapabilityModel,
    ExploratoryDomainCapabilityModel,
    ExploratoryEntityCapabilityModel,
    ExploratoryMeasureCapabilityModel,
    ExploratoryMetadataModel,
    GetModelDetailsRequest,
    GetModelDetailsResponse,
    MetricDetailModel,
    PartitionRequirementModel,
    RelationshipPathModel,
)
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot

_SAFE_CARDINALITIES = frozenset({"one_to_one", "many_to_one"})
_DATE_GRANULARITIES = ["day", "week", "month", "quarter", "year"]
_DATETIME_GRANULARITIES = ["hour", "day", "week", "month", "quarter", "year"]
_REQUEST_EXPLORATORY_LIMITS = {
    "max_aggregations": 20,
    "max_dimensions": 20,
    "max_filters": 50,
    "max_aggregation_filters": 20,
    "max_having": 20,
    "max_limit": 5_000,
}
_DIMENSION_FUNCTIONS = ["group_by", "filter", "count_non_null", "count_distinct"]
_MEASURE_BASE_FUNCTIONS = ["count_non_null", "count_distinct"]
_NUMERIC_MEASURE_TYPES = frozenset({"integer", "decimal"})
_COMPARABLE_MEASURE_TYPES = frozenset(
    {"integer", "decimal", "date", "datetime", "timestamptz", "string"}
)


def _measure_functions(measure: Any) -> list[str]:
    """Return only aggregations the exploratory validator can authorize."""
    functions = list(_MEASURE_BASE_FUNCTIONS)
    if measure.type in _NUMERIC_MEASURE_TYPES and not measure.non_additive:
        functions.extend(("sum", "avg"))
    if measure.type in _COMPARABLE_MEASURE_TYPES:
        functions.extend(("min", "max"))
    return functions


def raise_validation_error(
    error_code: str,
    message: str,
    *,
    http_status: int = 422,
    retryable_by_agent: bool = True,
    details: dict[str, Any] | None = None,
    suggested_fix: str = "",
) -> None:
    """Raise a structured DSLValidationError carrying a SelfHealingError payload."""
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


def suggest_close_matches(
    query: str,
    candidates: Iterable[str],
    *,
    limit: int = 3,
    cutoff: float = 0.4,
) -> list[str]:
    """Return bounded fuzzy name suggestions via difflib.get_close_matches."""
    unique = list(dict.fromkeys(candidates))
    if not unique or not query.strip():
        return []
    direct = difflib.get_close_matches(query, unique, n=limit, cutoff=cutoff)
    if direct:
        return direct
    lowered_map: dict[str, str] = {}
    for cand in unique:
        lowered_map.setdefault(cand.casefold(), cand)
    lowered_matches = difflib.get_close_matches(
        query.casefold(), list(lowered_map.keys()), n=limit, cutoff=cutoff
    )
    return [lowered_map[m] for m in lowered_matches]


class DomainIRResolver:
    """Caches parsed DomainIR objects per version_id and enforces tenant visibility."""

    def __init__(self, ir_cache: DomainIRCache) -> None:
        self._ir_cache = ir_cache
        self._parsed_by_domain: dict[str, tuple[str, DomainIR]] = {}

    def get_ir(self, snapshot: DomainSnapshot) -> DomainIR:
        """Return a cached DomainIR for snapshot, reconstructing when version_id changes."""
        cached = self._parsed_by_domain.get(snapshot.domain)
        if cached is not None and cached[0] == snapshot.version_id:
            return cached[1]
        domain_ir = DomainIR.from_dict(snapshot.compiled_ir)
        if domain_ir.tenant_id != snapshot.tenant_id:
            domain_ir = replace(domain_ir, tenant_id=snapshot.tenant_id)
        self._parsed_by_domain[snapshot.domain] = (snapshot.version_id, domain_ir)
        return domain_ir

    @staticmethod
    def is_tenant_allowed(domain_ir: DomainIR, tenant_id: str) -> bool:
        return domain_ir.tenant_id is not None and domain_ir.tenant_id == tenant_id

    def assert_tenant_allowed(self, domain_ir: DomainIR, caller: CallerContext) -> None:
        if not self.is_tenant_allowed(domain_ir, caller.tenant_id):
            raise_validation_error(
                "TENANT_FORBIDDEN",
                f"Tenant '{caller.tenant_id}' is not authorized for domain '{domain_ir.domain}'.",
                http_status=403,
                retryable_by_agent=False,
                details={"domain": domain_ir.domain},
                suggested_fix="Omit the domain filter or choose a domain authorized for your tenant.",
            )

    def resolve_visible_domains(
        self,
        domain: str | None,
        caller: CallerContext,
    ) -> list[DomainIR]:
        """Resolve an explicit domain (enforcing tenant access) or all tenant-visible domains."""
        snapshots = self._ir_cache.snapshots()
        if domain is not None:
            snap = snapshots.get(domain)
            if snap is None:
                visible = sorted(
                    ir.domain
                    for item in snapshots.values()
                    if self.is_tenant_allowed(ir := self.get_ir(item), caller.tenant_id)
                )
                raise_validation_error(
                    "UNKNOWN_DOMAIN",
                    f"Domain '{domain}' does not exist or is not published.",
                    details={"domain": domain, "available_domains": visible},
                    suggested_fix=(
                        f"Use one of the available domains: {', '.join(visible)}"
                        if visible
                        else "Call get_model_details without a domain filter."
                    ),
                )
            assert snap is not None
            ir = self.get_ir(snap)
            self.assert_tenant_allowed(ir, caller)
            return [ir]

        visible_irs = [
            ir
            for snap in snapshots.values()
            if self.is_tenant_allowed(ir := self.get_ir(snap), caller.tenant_id)
        ]
        visible_irs.sort(key=lambda item: item.domain)
        return visible_irs

    def check_qualified_domain_access(self, symbol: str, caller: CallerContext) -> None:
        """Fail with 403 TENANT_FORBIDDEN if a qualified ref targets a restricted domain."""
        if "." not in symbol:
            return
        prefix = symbol.split(".", 1)[0]
        snap = self._ir_cache.snapshots().get(prefix)
        if snap is not None:
            self.assert_tenant_allowed(self.get_ir(snap), caller)


def _dimension_granularity(dim: DimensionDef) -> list[str]:
    if dim.type == "date":
        return list(_DATE_GRANULARITIES)
    if dim.type in {"datetime", "timestamptz"}:
        return list(_DATETIME_GRANULARITIES)
    return []


def _build_dimension_detail(
    dim: DimensionDef,
    *,
    enum_preview_limit: int,
    caller: CallerContext | None = None,
) -> DimensionDetailModel:
    action, mask_strategy = (
        evaluate_cls_access(
            caller,
            sensitivity=dim.sensitivity,
            cls_policy=dim.cls_policy,
        )
        if caller is not None
        else ("allow_raw", None)
    )
    is_masked = action == "mask"
    items = [] if is_masked else list(dim.enum_mapping.items())
    truncated = len(items) > enum_preview_limit
    preview_items = items[:enum_preview_limit]
    return DimensionDetailModel(
        name=dim.name,
        type=dim.type,
        description=dim.description,
        granularity=_dimension_granularity(dim),
        allow_live_lookup=False if is_masked else dim.allow_live_lookup,
        sensitivity=dim.sensitivity,
        masked=is_masked,
        mask_strategy=mask_strategy if is_masked else None,
        enum_preview=[
            EnumPreviewItem(value=str(code), aliases=[str(a) for a in aliases])
            for code, aliases in preview_items
        ],
        enum_truncated=truncated,
    )


def _build_partition_model(entity: EntityIR) -> PartitionRequirementModel | None:
    ps = entity.physical_source
    if ps is None or ps.partition is None:
        return None
    part = ps.partition
    return PartitionRequirementModel(
        required=part.require_filter,
        column=part.column,
        dimension=part.dimension,
        max_range_days=part.max_range_days,
        time_unit=part.physical_format,
    )


def _collect_relationship_paths(
    start_key: str,
    domain_ir: DomainIR,
    *,
    max_depth: int,
    max_paths: int,
) -> list[RelationshipPathModel]:
    """Export direct and safe multi-hop role-qualified paths from DomainIR.adjacency."""
    results: list[RelationshipPathModel] = []
    queue: deque[tuple[str, tuple[EdgeIR, ...], frozenset[str]]] = deque(
        [(start_key, (), frozenset({start_key}))]
    )

    while queue and len(results) < max_paths:
        current_key, path, visited = queue.popleft()
        depth = len(path) + 1
        for edge in domain_ir.edges_from(current_key):
            if edge.is_reverse:
                continue
            if depth > 1 and (
                edge.cardinality not in _SAFE_CARDINALITIES or edge.exclude_from_auto_path
            ):
                continue
            new_path = (*path, edge)
            if any(e.max_depth is not None and depth > e.max_depth for e in new_path):
                continue
            if depth > 1 and edge.target_entity in visited:
                continue

            edge_name = ".".join(e.name for e in new_path)
            cardinality = (
                edge.cardinality
                if depth == 1
                else (
                    "many_to_one"
                    if any(e.cardinality == "many_to_one" for e in new_path)
                    else "one_to_one"
                )
            )
            join_type = (
                edge.join_type
                if depth == 1
                else ("left" if any(e.join_type == "left" for e in new_path) else "inner")
            )
            results.append(
                RelationshipPathModel(
                    edge_name=edge_name,
                    source_entity=start_key,
                    target_entity=edge.target_entity,
                    cardinality=cardinality,
                    join_type=join_type,
                    role_prefix=f"{edge_name}.*",
                    description=edge.description,
                )
            )
            if len(results) >= max_paths:
                break

            if (
                depth < max_depth
                and edge.cardinality in _SAFE_CARDINALITIES
                and not edge.exclude_from_auto_path
                and edge.target_entity not in visited
            ):
                queue.append(
                    (
                        edge.target_entity,
                        new_path,
                        visited | frozenset({edge.target_entity}),
                    )
                )

    return results


def _build_entity_detail(
    entity_key: str,
    entity: EntityIR,
    domain_ir: DomainIR,
    *,
    enum_preview_limit: int,
    max_relationship_depth: int,
    max_relationship_paths: int,
    caller: CallerContext | None = None,
) -> EntityDetailModel:
    visible_dims: list[DimensionDetailModel] = []
    for dim in entity.dimensions.values():
        if dim.hidden:
            continue
        if caller is not None:
            action, _ = evaluate_cls_access(
                caller,
                sensitivity=dim.sensitivity,
                cls_policy=dim.cls_policy,
            )
            if action == "deny":
                continue
        visible_dims.append(
            _build_dimension_detail(
                dim, enum_preview_limit=enum_preview_limit, caller=caller
            )
        )
    relationships = _collect_relationship_paths(
        entity_key,
        domain_ir,
        max_depth=max_relationship_depth,
        max_paths=max_relationship_paths,
    )
    return EntityDetailModel(
        domain=entity.domain,
        name=entity.name,
        display_name=entity.display_name,
        description=entity.description,
        primary_key=entity.primary_key,
        default_time_dimension=entity.default_time_dimension,
        partition=_build_partition_model(entity),
        caveats=list(entity.caveats),
        dimensions=visible_dims,
        relationships=relationships,
    )


def _build_metric_detail(metric: MetricIR) -> MetricDetailModel:
    return MetricDetailModel(
        domain=metric.domain,
        name=metric.name,
        display_name=metric.display_name,
        type=metric.type,
        entity=metric.entity,
        expression=metric.expression,
        base_metric=metric.base_metric,
        base_expression=metric.base_expression,
        filters=list(metric.filters),
        non_additive=metric.non_additive,
        unit=metric.unit,
        description=metric.description,
    )


def _build_exploratory_metadata(
    domain_irs: Iterable[DomainIR], caller: CallerContext
) -> ExploratoryMetadataModel | None:
    """Expose advisory capabilities only when the caller passes published policy checks."""
    if not caller.can_execute_exploratory_query:
        return None

    domains: list[ExploratoryDomainCapabilityModel] = []
    for domain_ir in domain_irs:
        policy = domain_ir.exploratory_queries
        if not policy.enabled:
            continue
        if policy.allowed_roles and not set(caller.roles).intersection(policy.allowed_roles):
            continue

        entities: list[ExploratoryEntityCapabilityModel] = []
        for entity in domain_ir.entities.values():
            if not entity.exploratory.enabled:
                continue
            dimensions = [
                ExploratoryDimensionCapabilityModel(
                    name=dimension.name,
                    type=dimension.type,
                    functions=[
                        *_DIMENSION_FUNCTIONS,
                        *(["time"] if dimension.type in {"date", "datetime", "timestamptz"} else []),
                    ],
                )
                for dimension in entity.dimensions.values()
                if not dimension.hidden and dimension.sensitivity is None
            ]
            measures = [
                ExploratoryMeasureCapabilityModel(
                    name=measure.name,
                    type=measure.type,
                    functions=_measure_functions(measure),
                )
                for measure in entity.measures.values()
                if measure.allow_exploratory
            ]
            entities.append(
                ExploratoryEntityCapabilityModel(
                    name=entity.name,
                    dimensions=dimensions,
                    measures=measures,
                )
            )

        limits = {
            name: min(
                PLATFORM_EXPLORATORY_LIMITS[name],
                _REQUEST_EXPLORATORY_LIMITS.get(name, PLATFORM_EXPLORATORY_LIMITS[name]),
                getattr(policy, name) or PLATFORM_EXPLORATORY_LIMITS[name],
            )
            for name in PLATFORM_EXPLORATORY_LIMITS
        }
        domains.append(
            ExploratoryDomainCapabilityModel(
                domain=domain_ir.domain,
                entities=entities,
                limits=limits,
            )
        )

    return ExploratoryMetadataModel(domains=domains) if domains else None


class ModelDetailsService:

    def __init__(
        self,
        ir_cache: DomainIRCache,
        *,
        enum_preview_limit: int = 20,
        max_overview_domains: int = 20,
        max_overview_items: int = 30,
        max_relationship_depth: int = 2,
        max_relationship_paths: int = 50,
    ) -> None:
        if enum_preview_limit < 1:
            raise ValueError("enum_preview_limit must be >= 1")
        if max_overview_domains < 1 or max_overview_items < 1:
            raise ValueError("overview bounds must be >= 1")
        if max_relationship_depth < 1 or max_relationship_paths < 1:
            raise ValueError("relationship bounds must be >= 1")
        self._resolver = DomainIRResolver(ir_cache)
        self._enum_preview_limit = enum_preview_limit
        self._max_overview_domains = max_overview_domains
        self._max_overview_items = max_overview_items
        self._max_relationship_depth = max_relationship_depth
        self._max_relationship_paths = max_relationship_paths

    def _summarize_domain(self, domain_ir: DomainIR, *, bounded: bool) -> DomainSummaryModel:
        entity_names = sorted(domain_ir.entities.keys())
        metric_names = sorted(domain_ir.metrics.keys())
        if bounded:
            entity_names = entity_names[: self._max_overview_items]
            metric_names = metric_names[: self._max_overview_items]
        return DomainSummaryModel(
            domain=domain_ir.domain,
            display_name=domain_ir.display_name,
            datasource=domain_ir.datasource,
            timezone=domain_ir.timezone,
            entities=entity_names,
            metrics=metric_names,
        )

    def _resolve_entities(
        self,
        names: list[str],
        visible_irs: list[DomainIR],
        caller: CallerContext,
    ) -> tuple[list[EntityDetailModel], list[DomainIR]]:
        resolved: list[EntityDetailModel] = []
        seen: set[tuple[str, str]] = set()
        touched_domains: dict[str, DomainIR] = {}

        for raw_name in names:
            self._resolver.check_qualified_domain_access(raw_name, caller)
            matches: list[tuple[DomainIR, str, EntityIR]] = []
            for ir in visible_irs:
                ent_key = ir.resolve_entity_key(raw_name)
                if ent_key is None:
                    continue
                ent = ir.resolve_entity(ent_key)
                if ent is not None and self._resolver.is_tenant_allowed(ir, caller.tenant_id):
                    matches.append((ir, ent_key, ent))

            if not matches:
                candidates = [
                    name
                    for ir in visible_irs
                    for name in (*ir.entities.keys(), *(f"{ir.domain}.{k}" for k in ir.entities))
                ]
                suggestions = suggest_close_matches(raw_name, candidates)
                raise_validation_error(
                    "UNKNOWN_ENTITY",
                    f"Entity '{raw_name}' was not found in visible domains.",
                    details={"entity": raw_name, "suggested_matches": suggestions},
                    suggested_fix=(
                        f"Did you mean: {', '.join(suggestions)}?"
                        if suggestions
                        else "Call get_model_details without entity_names to list available entities."
                    ),
                )

            for ir, ent_key, ent in matches:
                dedup_key = (ent.domain, ent.name)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                touched_domains[ir.domain] = ir
                resolved.append(
                    _build_entity_detail(
                        ent_key,
                        ent,
                        ir,
                        enum_preview_limit=self._enum_preview_limit,
                        max_relationship_depth=self._max_relationship_depth,
                        max_relationship_paths=self._max_relationship_paths,
                        caller=caller,
                    )
                )

        return resolved, list(touched_domains.values())

    def _resolve_metrics(
        self,
        names: list[str],
        visible_irs: list[DomainIR],
        caller: CallerContext,
    ) -> tuple[list[MetricDetailModel], list[DomainIR]]:
        resolved: list[MetricDetailModel] = []
        seen: set[tuple[str, str]] = set()
        touched_domains: dict[str, DomainIR] = {}

        for raw_name in names:
            self._resolver.check_qualified_domain_access(raw_name, caller)
            matches: list[tuple[DomainIR, MetricIR]] = []
            for ir in visible_irs:
                metric = ir.resolve_metric(raw_name)
                if metric is not None:
                    matches.append((ir, metric))

            if not matches:
                candidates = [
                    name
                    for ir in visible_irs
                    for name in (*ir.metrics.keys(), *(f"{ir.domain}.{k}" for k in ir.metrics))
                ]
                suggestions = suggest_close_matches(raw_name, candidates)
                raise_validation_error(
                    "UNKNOWN_METRIC",
                    f"Metric '{raw_name}' was not found in visible domains.",
                    details={"metric": raw_name, "suggested_matches": suggestions},
                    suggested_fix=(
                        f"Did you mean: {', '.join(suggestions)}?"
                        if suggestions
                        else "Call get_model_details without metric_names to list available metrics."
                    ),
                )

            for ir, metric in matches:
                dedup_key = (metric.domain, metric.name)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                touched_domains[ir.domain] = ir
                resolved.append(_build_metric_detail(metric))

        return resolved, list(touched_domains.values())

    async def get_details(
        self,
        request: GetModelDetailsRequest,
        caller: CallerContext,
    ) -> GetModelDetailsResponse:
        """Return bounded domain overview or detailed entity/metric metadata."""
        visible_irs = self._resolver.resolve_visible_domains(request.domain, caller)
        entity_names = [n for n in (request.entity_names or ()) if n.strip()]
        metric_names = [n for n in (request.metric_names or ()) if n.strip()]

        if not entity_names and not metric_names:
            bounded_irs = visible_irs[: self._max_overview_domains]
            return GetModelDetailsResponse(
                domains=[self._summarize_domain(ir, bounded=True) for ir in bounded_irs],
                exploratory=_build_exploratory_metadata(bounded_irs, caller),
            )

        entities, entity_domains = self._resolve_entities(entity_names, visible_irs, caller)
        metrics, metric_domains = self._resolve_metrics(metric_names, visible_irs, caller)

        domain_map: dict[str, DomainIR] = {}
        for ir in (*entity_domains, *metric_domains):
            domain_map[ir.domain] = ir

        return GetModelDetailsResponse(
            domains=[
                self._summarize_domain(ir, bounded=True)
                for ir in sorted(domain_map.values(), key=lambda item: item.domain)
            ],
            entities=entities,
            metrics=metrics,
            exploratory=_build_exploratory_metadata(domain_map.values(), caller),
        )


__all__ = [
    "DomainIRResolver",
    "ModelDetailsService",
    "raise_validation_error",
    "suggest_close_matches",
]
