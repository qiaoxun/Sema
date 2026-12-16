from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from semantic_layer.domain.ir import DomainIR
from semantic_layer.domain.yaml_schema import (
    DomainBundle,
    EntityDef,
    GlossaryEntry,
    MetricDef,
    VerifiedQueryDef,
)
from semantic_layer.retrieval.tokenizer import tokenize_text

AssetType = Literal["entity", "metric", "glossary", "verified_query"]


class SemanticAssetCard(BaseModel):
    """Normalized searchable representation of a published semantic asset."""

    model_config = ConfigDict(frozen=True)

    domain: str
    asset_type: AssetType
    asset_name: str
    metadata_json: dict[str, Any]
    search_text: str
    tokenized_text: str


def _dedup_preserve(items: Iterable[str | None]) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in items if item and item.strip()))


def _join_search_parts(parts: Iterable[str | None]) -> str:
    return " ".join(part.strip() for part in parts if part and part.strip())


def _build_entity_card(domain: str, entity: EntityDef) -> SemanticAssetCard:
    visible_dimensions = [dim for dim in entity.dimensions if not dim.hidden]
    dimensions_meta: list[dict[str, Any]] = []
    dim_search_parts: list[str | None] = []

    for dim in visible_dimensions:
        aliases = _dedup_preserve(
            alias for alias_list in dim.enum_mapping.values() for alias in alias_list
        )
        enum_keys = _dedup_preserve(dim.enum_mapping.keys())
        dim_meta: dict[str, Any] = {
            "name": dim.name,
            "type": dim.type,
        }
        if dim.description:
            dim_meta["description"] = dim.description
        if aliases:
            dim_meta["aliases"] = aliases
        dimensions_meta.append(dim_meta)

        dim_search_parts.extend([dim.name, dim.description, *aliases, *enum_keys])

    metadata_json: dict[str, Any] = {
        "name": entity.name,
        "display_name": entity.display_name,
        "description": entity.description,
        "caveats": list(entity.caveats),
        "dimensions": dimensions_meta,
    }
    search_text = _join_search_parts(
        [
            entity.name,
            entity.display_name,
            entity.description,
            *entity.caveats,
            *dim_search_parts,
        ]
    )
    return SemanticAssetCard(
        domain=domain,
        asset_type="entity",
        asset_name=entity.name,
        metadata_json=metadata_json,
        search_text=search_text,
        tokenized_text=tokenize_text(search_text),
    )


def _build_metric_card(
    domain: str,
    metric: MetricDef,
    glossary_by_metric: dict[str, list[GlossaryEntry]],
) -> SemanticAssetCard:
    linked_entries = [
        *glossary_by_metric.get(metric.name, ()),
        *glossary_by_metric.get(f"{domain}.{metric.name}", ()),
    ]
    synonyms = _dedup_preserve(syn for entry in linked_entries for syn in entry.synonyms)
    linked_terms = _dedup_preserve(entry.term for entry in linked_entries)

    metadata_json: dict[str, Any] = {
        "name": metric.name,
        "display_name": metric.display_name,
        "type": metric.type,
        "entity": metric.entity,
        "base_metric": metric.base_metric,
        "description": metric.description,
        "unit": metric.unit,
        "non_additive": metric.non_additive,
        "synonyms": synonyms,
    }
    search_text = _join_search_parts(
        [
            metric.name,
            metric.display_name,
            metric.type,
            metric.entity,
            metric.base_metric,
            metric.description,
            metric.unit,
            *synonyms,
            *linked_terms,
        ]
    )
    return SemanticAssetCard(
        domain=domain,
        asset_type="metric",
        asset_name=metric.name,
        metadata_json=metadata_json,
        search_text=search_text,
        tokenized_text=tokenize_text(search_text),
    )


def _build_glossary_card(domain: str, entry: GlossaryEntry) -> SemanticAssetCard:
    metadata_json: dict[str, Any] = {
        "term": entry.term,
        "synonyms": list(entry.synonyms),
        "definition": entry.definition,
        "mapped_metrics": list(entry.mapped_metrics),
    }
    search_text = _join_search_parts(
        [
            entry.term,
            *entry.synonyms,
            entry.definition,
            *entry.mapped_metrics,
        ]
    )
    return SemanticAssetCard(
        domain=domain,
        asset_type="glossary",
        asset_name=entry.term,
        metadata_json=metadata_json,
        search_text=search_text,
        tokenized_text=tokenize_text(search_text),
    )


def _build_verified_query_card(domain: str, vq: VerifiedQueryDef) -> SemanticAssetCard:
    raw_metrics = vq.dsl.get("metrics")
    metrics = (
        _dedup_preserve(str(m) for m in raw_metrics if m is not None)
        if isinstance(raw_metrics, list)
        else []
    )
    raw_dimensions = vq.dsl.get("dimensions")
    dimensions = (
        _dedup_preserve(str(d) for d in raw_dimensions if d is not None)
        if isinstance(raw_dimensions, list)
        else []
    )

    time_dim_raw = vq.dsl.get("time_dimension")
    time_dim_name = (
        str(time_dim_raw["dimension"])
        if isinstance(time_dim_raw, dict) and time_dim_raw.get("dimension")
        else None
    )
    raw_filters = vq.dsl.get("filters")
    filter_fields = (
        [
            str(f["field"])
            for f in raw_filters
            if isinstance(f, dict) and f.get("field")
        ]
        if isinstance(raw_filters, list)
        else []
    )

    metadata_json: dict[str, Any] = {
        "id": vq.id,
        "question": vq.question,
        "metrics": metrics,
        "dimensions": dimensions,
        "dsl": dict(vq.dsl),
    }
    search_text = _join_search_parts(
        [
            vq.id,
            vq.question,
            *metrics,
            *dimensions,
            time_dim_name,
            *filter_fields,
        ]
    )
    return SemanticAssetCard(
        domain=domain,
        asset_type="verified_query",
        asset_name=vq.id,
        metadata_json=metadata_json,
        search_text=search_text,
        tokenized_text=tokenize_text(search_text),
    )


def build_asset_cards(
    bundle: DomainBundle,
    domain_ir: DomainIR | None = None,
) -> list[SemanticAssetCard]:
    """Build deterministic redacted search cards for all four semantic asset types."""
    _ = domain_ir
    domain = bundle.domain

    glossary_by_metric: dict[str, list[GlossaryEntry]] = {}
    for entry in bundle.glossary:
        for metric_ref in entry.mapped_metrics:
            glossary_by_metric.setdefault(metric_ref, []).append(entry)

    cards: list[SemanticAssetCard] = []
    cards.extend(_build_entity_card(domain, entity) for entity in bundle.entities)
    cards.extend(
        _build_metric_card(domain, metric, glossary_by_metric)
        for metric in bundle.metrics
    )
    cards.extend(_build_glossary_card(domain, entry) for entry in bundle.glossary)
    cards.extend(
        _build_verified_query_card(domain, vq) for vq in bundle.verified_queries
    )
    return cards
