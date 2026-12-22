from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from semantic_layer.domain.yaml_schema import (
    DimensionDef,
    DomainBundle,
    EntityExploratoryPolicy,
    ExploratoryQueryPolicy,
    JoinType,
    MeasureDef,
    MetricType,
    PhysicalSource,
    RelationshipCardinality,
    RLSPolicy,
)

_T = TypeVar("_T")

CARDINALITY_WEIGHTS: dict[RelationshipCardinality, float] = {
    "one_to_one": 1.0,
    "many_to_one": 2.0,
    "one_to_many": 100.0,
    "many_to_many": math.inf,
}

REVERSE_CARDINALITY: dict[RelationshipCardinality, RelationshipCardinality] = {
    "one_to_one": "one_to_one",
    "many_to_one": "one_to_many",
    "one_to_many": "many_to_one",
    "many_to_many": "many_to_many",
}


def _encode_float(value: float) -> float | str:
    if math.isnan(value):
        raise ValueError("NaN is not valid in strict RFC 8259 JSON")
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    return value


def _decode_float(value: float | str) -> float:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"inf", "+inf", "infinity", "+infinity"}:
            return math.inf
        if normalized in {"-inf", "-infinity"}:
            return -math.inf
    return float(value)


def _canonicalize_entity_ref(
    ref: str,
    local_domain: str,
    imports: Mapping[str, str],
) -> str:
    """Resolve an entity reference to its canonical graph key."""
    if "." not in ref:
        return ref
    if ref.count(".") > 1:
        return ref
    prefix, symbol = ref.split(".", 1)
    if prefix == local_domain:
        return symbol
    if prefix in imports:
        return f"{imports[prefix]}.{symbol}"
    if prefix in imports.values():
        return f"{prefix}.{symbol}"
    return ref


@dataclass(frozen=True, slots=True)
class EdgeIR:
    """Directed weighted edge in the domain join multigraph."""

    name: str
    source_entity: str
    target_entity: str
    cardinality: RelationshipCardinality
    weight: float
    join_on: str
    join_type: JoinType = "left"
    is_default: bool = False
    priority: float = 0.0
    exclude_from_auto_path: bool = False
    max_depth: int | None = None
    description: str | None = None
    is_reverse: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source_entity": self.source_entity,
            "target_entity": self.target_entity,
            "cardinality": self.cardinality,
            "weight": _encode_float(self.weight),
            "join_on": self.join_on,
            "join_type": self.join_type,
            "is_default": self.is_default,
            "priority": _encode_float(self.priority),
            "exclude_from_auto_path": self.exclude_from_auto_path,
            "max_depth": self.max_depth,
            "description": self.description,
            "is_reverse": self.is_reverse,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EdgeIR:
        return cls(
            name=str(data["name"]),
            source_entity=str(data["source_entity"]),
            target_entity=str(data["target_entity"]),
            cardinality=data["cardinality"],
            weight=_decode_float(data["weight"]),
            join_on=str(data["join_on"]),
            join_type=data.get("join_type", "left"),
            is_default=bool(data.get("is_default", False)),
            priority=_decode_float(data.get("priority", 0.0)),
            exclude_from_auto_path=bool(data.get("exclude_from_auto_path", False)),
            max_depth=data.get("max_depth"),
            description=data.get("description"),
            is_reverse=bool(data.get("is_reverse", False)),
        )


@dataclass(frozen=True, slots=True)
class EntityIR:
    """Compiled semantic entity representation."""

    name: str
    domain: str
    primary_key: str
    display_name: str | None = None
    description: str | None = None
    physical_source: PhysicalSource | None = None
    default_time_dimension: str | None = None
    caveats: tuple[str, ...] = ()
    rls_policies: tuple[RLSPolicy, ...] = ()
    exploratory: EntityExploratoryPolicy = field(default_factory=EntityExploratoryPolicy)
    measures: dict[str, MeasureDef] = field(default_factory=dict)
    dimensions: dict[str, DimensionDef] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "domain": self.domain,
            "primary_key": self.primary_key,
            "display_name": self.display_name,
            "description": self.description,
            "physical_source": (
                self.physical_source.model_dump(mode="json")
                if self.physical_source is not None
                else None
            ),
            "default_time_dimension": self.default_time_dimension,
            "caveats": list(self.caveats),
            "rls_policies": [p.model_dump(mode="json") for p in self.rls_policies],
            "exploratory": self.exploratory.model_dump(mode="json"),
            "measures": [m.model_dump(mode="json") for m in self.measures.values()],
            "dimensions": [d.model_dump(mode="json") for d in self.dimensions.values()],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EntityIR:
        phys_raw = data.get("physical_source")
        measures_list = [MeasureDef.model_validate(m) for m in data.get("measures", [])]
        dims_list = [DimensionDef.model_validate(d) for d in data.get("dimensions", [])]
        return cls(
            name=str(data["name"]),
            domain=str(data["domain"]),
            primary_key=str(data["primary_key"]),
            display_name=data.get("display_name"),
            description=data.get("description"),
            physical_source=(
                PhysicalSource.model_validate(phys_raw) if phys_raw is not None else None
            ),
            default_time_dimension=data.get("default_time_dimension"),
            caveats=tuple(data.get("caveats", ())),
            rls_policies=tuple(
                RLSPolicy.model_validate(p) for p in data.get("rls_policies", ())
            ),
            exploratory=EntityExploratoryPolicy.model_validate(
                data.get("exploratory", {})
            ),
            measures={m.name: m for m in measures_list},
            dimensions={d.name: d for d in dims_list},
        )


@dataclass(frozen=True, slots=True)
class MetricIR:
    """Compiled semantic metric representation."""

    name: str
    domain: str
    type: MetricType
    display_name: str | None = None
    entity: str | None = None
    expression: str | None = None
    base_metric: str | None = None
    base_expression: str | None = None
    filters: tuple[str, ...] = ()
    non_additive: bool = False
    unit: str | None = None
    description: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "domain": self.domain,
            "type": self.type,
            "display_name": self.display_name,
            "entity": self.entity,
            "expression": self.expression,
            "base_metric": self.base_metric,
            "base_expression": self.base_expression,
            "filters": list(self.filters),
            "non_additive": self.non_additive,
            "unit": self.unit,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MetricIR:
        return cls(
            name=str(data["name"]),
            domain=str(data["domain"]),
            type=data["type"],
            display_name=data.get("display_name"),
            entity=data.get("entity"),
            expression=data.get("expression"),
            base_metric=data.get("base_metric"),
            base_expression=data.get("base_expression"),
            filters=tuple(data.get("filters", ())),
            non_additive=bool(data.get("non_additive", False)),
            unit=data.get("unit"),
            description=data.get("description"),
        )


@dataclass(slots=True)
class DomainIR:
    """Compiled domain intermediate representation with directed weighted multigraph."""

    version: str
    domain: str
    datasource: str
    timezone: str = "UTC"
    exploratory_queries: ExploratoryQueryPolicy = field(
        default_factory=ExploratoryQueryPolicy
    )
    display_name: str | None = None
    tenant_id: str | None = None
    imports: dict[str, str] = field(default_factory=dict)
    entities: dict[str, EntityIR] = field(default_factory=dict)
    imported_entities: dict[str, EntityIR] = field(default_factory=dict)
    metrics: dict[str, MetricIR] = field(default_factory=dict)
    imported_metrics: dict[str, MetricIR] = field(default_factory=dict)
    edges: list[EdgeIR] = field(default_factory=list)
    adjacency: dict[str, list[EdgeIR]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self.rebuild_adjacency()

    def rebuild_adjacency(self) -> None:
        adj: dict[str, list[EdgeIR]] = {}
        for edge in self.edges:
            adj.setdefault(edge.source_entity, []).append(edge)
        self.adjacency = adj

    def _resolve_imported_domain(self, prefix: str) -> str | None:
        if prefix in self.imports:
            return self.imports[prefix]
        if prefix in self.imports.values():
            return prefix
        return None

    def _resolve_symbol(
        self,
        name: str,
        local_map: Mapping[str, _T],
        imported_map: Mapping[str, _T],
    ) -> _T | None:
        if "." not in name:
            return local_map.get(name)
        if name.count(".") > 1:
            return None
        prefix, symbol = name.split(".", 1)
        if prefix == self.domain:
            return local_map.get(symbol)
        target_domain = self._resolve_imported_domain(prefix)
        if target_domain is None:
            return None
        return imported_map.get(f"{target_domain}.{symbol}")

    def resolve_entity_key(self, name: str) -> str | None:
        """Resolve a local or imported entity reference to its canonical graph key."""
        if "." not in name:
            return name if name in self.entities else None
        if name.count(".") > 1:
            return None
        prefix, symbol = name.split(".", 1)
        if prefix == self.domain:
            return symbol if symbol in self.entities else None
        target_domain = self._resolve_imported_domain(prefix)
        if target_domain is None:
            return None
        key = f"{target_domain}.{symbol}"
        return key if key in self.imported_entities else None

    def resolve_entity(self, name: str) -> EntityIR | None:
        """Resolve an entity by local name, domain.entity, or import alias.entity."""
        return self._resolve_symbol(name, self.entities, self.imported_entities)

    def resolve_metric(self, name: str) -> MetricIR | None:
        """Resolve a metric by local name, domain.metric, or import alias.metric."""
        return self._resolve_symbol(name, self.metrics, self.imported_metrics)

    def edges_from(self, entity_name: str) -> list[EdgeIR]:
        """Return all outgoing directed edges from the given entity."""
        key = self.resolve_entity_key(entity_name)
        if key is None:
            key = _canonicalize_entity_ref(entity_name, self.domain, self.imports)
        return list(self.adjacency.get(key, ()))

    def to_dict(self) -> dict[str, Any]:
        """Serialize into strict RFC 8259 JSON-compatible dict (safe for PG JSONB)."""
        return {
            "version": self.version,
            "domain": self.domain,
            "datasource": self.datasource,
            "timezone": self.timezone,
            "exploratory_queries": self.exploratory_queries.model_dump(mode="json"),
            "display_name": self.display_name,
            "tenant_id": self.tenant_id,
            "imports": dict(self.imports),
            "entities": {k: v.to_dict() for k, v in self.entities.items()},
            "imported_entities": {
                k: v.to_dict() for k, v in self.imported_entities.items()
            },
            "metrics": {k: v.to_dict() for k, v in self.metrics.items()},
            "imported_metrics": {
                k: v.to_dict() for k, v in self.imported_metrics.items()
            },
            "edges": [edge.to_dict() for edge in self.edges],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DomainIR:
        """Deserialize a compiled DomainIR from a JSON-compatible dictionary."""
        return cls(
            version=str(data["version"]),
            domain=str(data["domain"]),
            datasource=str(data["datasource"]),
            timezone=str(data.get("timezone", "UTC")),
            exploratory_queries=ExploratoryQueryPolicy.model_validate(
                data.get("exploratory_queries", {})
            ),
            display_name=data.get("display_name"),
            tenant_id=str(data["tenant_id"]) if data.get("tenant_id") else None,
            imports={str(k): str(v) for k, v in data.get("imports", {}).items()},
            entities={
                str(k): EntityIR.from_dict(v)
                for k, v in data.get("entities", {}).items()
            },
            imported_entities={
                str(k): EntityIR.from_dict(v)
                for k, v in data.get("imported_entities", {}).items()
            },
            metrics={
                str(k): MetricIR.from_dict(v)
                for k, v in data.get("metrics", {}).items()
            },
            imported_metrics={
                str(k): MetricIR.from_dict(v)
                for k, v in data.get("imported_metrics", {}).items()
            },
            edges=[EdgeIR.from_dict(e) for e in data.get("edges", [])],
        )


def build_domain_ir(
    bundle: DomainBundle,
    imported_irs: Mapping[str, DomainIR] | None = None,
    *,
    tenant_id: str | None = None,
) -> DomainIR:
    """Compile a validated DomainBundle and optional imported DomainIRs into a DomainIR."""
    imports: dict[str, str] = {
        (imp.alias or imp.domain): imp.domain for imp in bundle.imports
    }

    entities: dict[str, EntityIR] = {
        entity.name: EntityIR(
            name=entity.name,
            domain=bundle.domain,
            primary_key=entity.primary_key,
            display_name=entity.display_name,
            description=entity.description,
            physical_source=entity.physical_source,
            default_time_dimension=entity.default_time_dimension,
            caveats=tuple(entity.caveats),
            rls_policies=tuple(entity.rls_policies),
            exploratory=entity.exploratory,
            measures={m.name: m for m in entity.measures},
            dimensions={d.name: d for d in entity.dimensions},
        )
        for entity in bundle.entities
    }

    metrics: dict[str, MetricIR] = {
        metric.name: MetricIR(
            name=metric.name,
            domain=bundle.domain,
            type=metric.type,
            display_name=metric.display_name,
            entity=metric.entity,
            expression=metric.expression,
            base_metric=metric.base_metric,
            base_expression=metric.base_expression,
            filters=tuple(metric.filters),
            non_additive=metric.non_additive,
            unit=metric.unit,
            description=metric.description,
        )
        for metric in bundle.metrics
    }

    imported_entities: dict[str, EntityIR] = {}
    imported_metrics: dict[str, MetricIR] = {}
    edges: list[EdgeIR] = []

    if imported_irs:
        for imp in bundle.imports:
            imp_ir = imported_irs.get(imp.domain)
            if imp_ir is None:
                continue
            for ent_name, ent_ir in imp_ir.entities.items():
                imported_entities[f"{imp.domain}.{ent_name}"] = ent_ir
            for met_name, met_ir in imp_ir.metrics.items():
                imported_metrics[f"{imp.domain}.{met_name}"] = met_ir
            for imp_edge in imp_ir.edges:
                src = (
                    f"{imp.domain}.{imp_edge.source_entity}"
                    if imp_edge.source_entity in imp_ir.entities
                    else imp_edge.source_entity
                )
                tgt = (
                    f"{imp.domain}.{imp_edge.target_entity}"
                    if imp_edge.target_entity in imp_ir.entities
                    else imp_edge.target_entity
                )
                edges.append(
                    EdgeIR(
                        name=imp_edge.name,
                        source_entity=src,
                        target_entity=tgt,
                        cardinality=imp_edge.cardinality,
                        weight=imp_edge.weight,
                        join_on=imp_edge.join_on,
                        join_type=imp_edge.join_type,
                        is_default=imp_edge.is_default,
                        priority=imp_edge.priority,
                        exclude_from_auto_path=imp_edge.exclude_from_auto_path,
                        max_depth=imp_edge.max_depth,
                        description=imp_edge.description,
                        is_reverse=imp_edge.is_reverse,
                    )
                )

    for entity in bundle.entities:
        for rel in entity.relationships:
            target = _canonicalize_entity_ref(rel.target_entity, bundle.domain, imports)
            base_weight = CARDINALITY_WEIGHTS[rel.cardinality]
            if math.isinf(base_weight):
                forward_weight = math.inf
            else:
                default_offset = -0.1 if (rel.is_default and rel.priority == 0.0) else 0.0
                forward_weight = base_weight + default_offset + rel.priority

            edges.append(
                EdgeIR(
                    name=rel.name,
                    source_entity=entity.name,
                    target_entity=target,
                    cardinality=rel.cardinality,
                    weight=forward_weight,
                    join_on=rel.join_on,
                    join_type=rel.join_type,
                    is_default=rel.is_default,
                    priority=rel.priority,
                    exclude_from_auto_path=rel.exclude_from_auto_path,
                    max_depth=rel.max_depth,
                    description=rel.description,
                    is_reverse=False,
                )
            )

            reverse_cardinality = REVERSE_CARDINALITY[rel.cardinality]
            edges.append(
                EdgeIR(
                    name=f"__rev_{entity.name}_{rel.name}",
                    source_entity=target,
                    target_entity=entity.name,
                    cardinality=reverse_cardinality,
                    weight=CARDINALITY_WEIGHTS[reverse_cardinality],
                    join_on=rel.join_on,
                    join_type=rel.join_type,
                    is_default=False,
                    priority=0.0,
                    exclude_from_auto_path=rel.exclude_from_auto_path,
                    max_depth=rel.max_depth,
                    description=rel.description,
                    is_reverse=True,
                )
            )

    return DomainIR(
        version=bundle.version,
        domain=bundle.domain,
        datasource=bundle.datasource,
        timezone=bundle.timezone,
        exploratory_queries=bundle.exploratory_queries,
        display_name=bundle.display_name,
        tenant_id=tenant_id,
        imports=imports,
        entities=entities,
        imported_entities=imported_entities,
        metrics=metrics,
        imported_metrics=imported_metrics,
        edges=edges,
    )
