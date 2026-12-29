from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp, parse_one

from semantic_layer.storage.crawler import CrawledColumnSpec, StoredTableSnapshot

DriftSeverity = Literal["breaking", "warning", "info"]
DriftKind = Literal[
    "TABLE_MISSING",
    "COLUMN_MISSING",
    "TYPE_CHANGED",
    "NULLABLE_CHANGED",
    "PARTITION_CHANGED",
    "NEW_COLUMN",
]


class DriftFinding(BaseModel):
    """Single detected difference between physical schema snapshots and a domain IR."""

    model_config = ConfigDict(frozen=True)

    severity: DriftSeverity
    kind: DriftKind
    domain: str
    entity: str
    table: str
    column: str | None = None
    message: str
    expected: str | None = None
    actual: str | None = None
    impacted_assets: list[str] = Field(default_factory=list)


class DriftReport(BaseModel):
    """Aggregated schema drift report for one or more semantic domains."""

    model_config = ConfigDict(frozen=True)

    domains: list[str] = Field(default_factory=list)
    breaking_count: int = 0
    warning_count: int = 0
    info_count: int = 0
    findings: list[DriftFinding] = Field(default_factory=list)


_NUMERIC_TYPES = frozenset(
    {
        "int",
        "int2",
        "int4",
        "int8",
        "integer",
        "bigint",
        "smallint",
        "tinyint",
        "mediumint",
        "decimal",
        "numeric",
        "float",
        "float4",
        "float8",
        "double",
        "double precision",
        "real",
    }
)
_STRING_TYPES = frozenset(
    {
        "string",
        "text",
        "varchar",
        "char",
        "character varying",
        "character",
        "bpchar",
        "json",
        "jsonb",
        "uuid",
    }
)
_DATE_TYPES = frozenset({"date"})
_DATETIME_TYPES = frozenset(
    {
        "datetime",
        "timestamp",
        "timestamptz",
        "timestamp without time zone",
        "timestamp with time zone",
    }
)
_BOOL_TYPES = frozenset({"boolean", "bool"})


def _normalize_type_family(raw_type: str | None) -> str:
    if not raw_type:
        return "unknown"
    base = re.sub(r"\([^)]*\)", "", raw_type.strip().lower()).strip()
    base = re.sub(r"\s+unsigned$", "", base).strip()
    if base in _NUMERIC_TYPES:
        if any(tok in base for tok in ("decimal", "numeric", "float", "double", "real")):
            return "numeric_float"
        return "numeric_int"
    if base in _STRING_TYPES:
        return "string"
    if base in _DATE_TYPES:
        return "date"
    if base in _DATETIME_TYPES:
        return "datetime"
    if base in _BOOL_TYPES:
        return "boolean"
    return base or "unknown"


def _expected_type_family(semantic_type: str | None) -> str:
    if not semantic_type:
        return "unknown"
    low = semantic_type.strip().lower()
    if low == "integer":
        return "numeric_int"
    if low in {"decimal", "double", "float"}:
        return "numeric_float"
    if low in {"date"}:
        return "date"
    if low in {"datetime", "timestamp", "timestamptz"}:
        return "datetime"
    if low in {"boolean", "bool"}:
        return "boolean"
    if low in {"string", "text"}:
        return "string"
    return _normalize_type_family(low)


def _types_compatible(expected_family: str, actual_family: str) -> bool:
    if expected_family in {"unknown", "string"} and actual_family == "string":
        return True
    if expected_family == actual_family:
        return True
    if {expected_family, actual_family} <= {"numeric_int", "numeric_float"}:
        return True
    if {expected_family, actual_family} <= {"date", "datetime"}:
        return False
    return expected_family == "unknown" or actual_family == "unknown"


def _split_table_ref(raw_table: str) -> tuple[str | None, str]:
    cleaned = raw_table.strip().replace("`", "").replace('"', "")
    parts = [p.strip() for p in cleaned.split(".") if p.strip()]
    if len(parts) >= 2:
        return parts[-2].lower(), parts[-1].lower()
    return None, parts[0].lower() if parts else ""


def _build_snapshot_index(
    snapshots: Sequence[StoredTableSnapshot],
) -> tuple[dict[tuple[str, str], StoredTableSnapshot], dict[str, list[StoredTableSnapshot]]]:
    by_qualified: dict[tuple[str, str], StoredTableSnapshot] = {}
    by_name: dict[str, list[StoredTableSnapshot]] = {}
    for snap in snapshots:
        key = (snap.schema_name.lower(), snap.table_name.lower())
        by_qualified[key] = snap
        by_name.setdefault(snap.table_name.lower(), []).append(snap)
    return by_qualified, by_name


def _find_snapshot(
    raw_table: str,
    by_qualified: Mapping[tuple[str, str], StoredTableSnapshot],
    by_name: Mapping[str, list[StoredTableSnapshot]],
) -> StoredTableSnapshot | None:
    schema_name, table_name = _split_table_ref(raw_table)
    if schema_name is not None:
        return by_qualified.get((schema_name, table_name))
    candidates = by_name.get(table_name, [])
    if len(candidates) == 1:
        return candidates[0]
    return None


def _extract_join_columns(join_on: str, entity_name: str, target_entity: str) -> dict[str, set[str]]:
    refs: dict[str, set[str]] = {}
    try:
        expr = parse_one(join_on)
    except Exception:  # noqa: BLE001 — fallback to skipping unparseable expressions
        return refs
    for col in expr.find_all(exp.Column):
        if not col.name:
            continue
        tbl = col.table.lower() if col.table else ""
        if tbl == entity_name.lower():
            refs.setdefault(entity_name, set()).add(col.name.lower())
        elif tbl == target_entity.lower():
            refs.setdefault(target_entity, set()).add(col.name.lower())
    return refs


def _impacted_metrics_for_entity(
    compiled_ir: Mapping[str, Any],
    entity_name: str,
    *,
    field_name: str | None = None,
) -> list[str]:
    metrics_raw = compiled_ir.get("metrics") or {}
    if not isinstance(metrics_raw, Mapping):
        return []
    direct: set[str] = set()
    for name, metric in metrics_raw.items():
        if not isinstance(metric, Mapping):
            continue
        m_entity = str(metric.get("entity") or "")
        expr_text = str(metric.get("expression") or "")
        filters = " ".join(str(f) for f in (metric.get("filters") or ()))
        if m_entity == entity_name and (
            field_name is None
            or re.search(rf"\b{re.escape(field_name)}\b", f"{expr_text} {filters}")
        ):
            direct.add(f"metric:{name}")
    # Propagate through composite/derived metric dependencies and composite expressions.
    changed = True
    impacted_names = {item.removeprefix("metric:") for item in direct}
    while changed:
        changed = False
        for name, metric in metrics_raw.items():
            if name in impacted_names or not isinstance(metric, Mapping):
                continue
            deps = {str(d) for d in (metric.get("dependencies") or ())}
            base_metric = metric.get("base_metric")
            if base_metric:
                deps.add(str(base_metric))
            if metric.get("type") == "composite" and isinstance(metric.get("expression"), str):
                deps.update(re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", metric["expression"]))
            if deps & impacted_names:
                impacted_names.add(name)
                direct.add(f"metric:{name}")
                changed = True
    return sorted(direct)


def _extract_partition_cols(partition_info: Mapping[str, Any] | None) -> set[str]:
    if not partition_info:
        return set()
    cols: set[str] = set()
    raw = partition_info.get("columns") or partition_info.get("partition_columns")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                cols.add(item.strip().lower())
    single = partition_info.get("column")
    if isinstance(single, str) and single.strip():
        cols.add(single.strip().lower())
    return cols


def detect_domain_drift(
    domain: str,
    compiled_ir: Mapping[str, Any],
    snapshots: Sequence[StoredTableSnapshot],
) -> list[DriftFinding]:
    """Compare one domain's compiled IR against crawled physical schema snapshots."""
    by_qualified, by_name = _build_snapshot_index(snapshots)
    entities = compiled_ir.get("entities") or {}
    if not isinstance(entities, Mapping):
        return []

    # Collect join key columns per entity from forward edges.
    join_cols_by_entity: dict[str, set[str]] = {}
    for edge in compiled_ir.get("edges") or []:
        if not isinstance(edge, Mapping) or edge.get("is_reverse"):
            continue
        src = str(edge.get("source_entity") or "")
        tgt = str(edge.get("target_entity") or "")
        join_on = str(edge.get("join_on") or "")
        if src and tgt and join_on:
            extracted = _extract_join_columns(join_on, src, tgt)
            for ent_key, col_set in extracted.items():
                join_cols_by_entity.setdefault(ent_key, set()).update(col_set)

    findings: list[DriftFinding] = []
    for entity_name, entity in entities.items():
        if not isinstance(entity, Mapping):
            continue
        phys = entity.get("physical_source") or {}
        if not isinstance(phys, Mapping):
            continue
        raw_table = phys.get("table")
        if not isinstance(raw_table, str) or not raw_table.strip():
            # Virtual views are derived SQL; skip direct table-column parity checks.
            continue

        snap = _find_snapshot(raw_table, by_qualified, by_name)
        if snap is None:
            findings.append(
                DriftFinding(
                    severity="breaking",
                    kind="TABLE_MISSING",
                    domain=domain,
                    entity=str(entity_name),
                    table=raw_table,
                    message=f"Physical table '{raw_table}' was not found in crawled schema snapshots.",
                    expected=raw_table,
                    actual=None,
                    impacted_assets=[
                        f"entity:{entity_name}",
                        *_impacted_metrics_for_entity(compiled_ir, str(entity_name)),
                    ],
                )
            )
            continue

        cols_by_name: dict[str, CrawledColumnSpec] = {
            c.name.lower(): c for c in snap.columns_json
        }
        referenced_cols: set[str] = set()

        def _check_column(
            col_name: str,
            *,
            semantic_type: str | None,
            asset_label: str,
            field_name: str | None,
            _cols: dict[str, CrawledColumnSpec] = cols_by_name,
            _refs: set[str] = referenced_cols,
            _entity_name: str = str(entity_name),
            _raw_table: str = raw_table,
        ) -> None:
            col_key = col_name.lower()
            _refs.add(col_key)
            col_spec = _cols.get(col_key)
            impacted = [
                f"entity:{_entity_name}",
                asset_label,
                *_impacted_metrics_for_entity(compiled_ir, _entity_name, field_name=field_name),
            ]
            if col_spec is None:
                findings.append(
                    DriftFinding(
                        severity="breaking",
                        kind="COLUMN_MISSING",
                        domain=domain,
                        entity=_entity_name,
                        table=_raw_table,
                        column=col_name,
                        message=f"Column '{col_name}' referenced by {asset_label} is missing in '{_raw_table}'.",
                        expected=col_name,
                        actual=None,
                        impacted_assets=sorted(set(impacted)),
                    )
                )
                return

            if semantic_type:
                exp_fam = _expected_type_family(semantic_type)
                act_fam = _normalize_type_family(col_spec.type)
                if not _types_compatible(exp_fam, act_fam):
                    findings.append(
                        DriftFinding(
                            severity="breaking",
                            kind="TYPE_CHANGED",
                            domain=domain,
                            entity=_entity_name,
                            table=_raw_table,
                            column=col_name,
                            message=(
                                f"Column '{col_name}' type '{col_spec.type}' is incompatible "
                                f"with modeled type '{semantic_type}'."
                            ),
                            expected=semantic_type,
                            actual=col_spec.type,
                            impacted_assets=sorted(set(impacted)),
                        )
                    )

        # Primary key
        pk = entity.get("primary_key")
        if isinstance(pk, str) and pk.strip():
            _check_column(
                pk,
                semantic_type=None,
                asset_label=f"primary_key:{entity_name}.{pk}",
                field_name=None,
            )

        # Dimensions (serialized as list in DomainIR.to_dict(), also accept mapping)
        raw_dims = entity.get("dimensions") or ()
        dim_items: list[tuple[str, Mapping[str, Any]]] = (
            [(str(k), v) for k, v in raw_dims.items() if isinstance(v, Mapping)]
            if isinstance(raw_dims, Mapping)
            else [
                (str(item.get("name") or item.get("column") or ""), item)
                for item in raw_dims
                if isinstance(item, Mapping)
            ]
        )
        for dim_name, dim_def in dim_items:
            col_name = str(dim_def.get("column") or dim_name)
            _check_column(
                col_name,
                semantic_type=str(dim_def.get("type") or "") or None,
                asset_label=f"dimension:{entity_name}.{dim_name}",
                field_name=str(dim_name),
            )

        # Measures (serialized as list in DomainIR.to_dict(), also accept mapping)
        raw_measures = entity.get("measures") or ()
        measure_items: list[tuple[str, Mapping[str, Any]]] = (
            [(str(k), v) for k, v in raw_measures.items() if isinstance(v, Mapping)]
            if isinstance(raw_measures, Mapping)
            else [
                (str(item.get("name") or item.get("column") or ""), item)
                for item in raw_measures
                if isinstance(item, Mapping)
            ]
        )
        for m_name, m_def in measure_items:
            col_name = str(m_def.get("column") or m_name)
            _check_column(
                col_name,
                semantic_type=str(m_def.get("type") or "") or None,
                asset_label=f"measure:{entity_name}.{m_name}",
                field_name=str(m_name),
            )

        # RLS policies
        for rls in entity.get("rls_policies") or ():
            if not isinstance(rls, Mapping):
                continue
            rls_col = rls.get("column")
            if isinstance(rls_col, str) and rls_col.strip():
                _check_column(
                    rls_col,
                    semantic_type=None,
                    asset_label=f"rls:{entity_name}.{rls.get('name', rls_col)}",
                    field_name=None,
                )

        # Join key columns
        for j_col in sorted(join_cols_by_entity.get(str(entity_name), set())):
            if j_col not in referenced_cols:
                _check_column(
                    j_col,
                    semantic_type=None,
                    asset_label=f"relationship:{entity_name}.{j_col}",
                    field_name=None,
                )

        # Partition column check
        part_cfg = phys.get("partition")
        if isinstance(part_cfg, Mapping) and isinstance(part_cfg.get("column"), str):
            p_col = str(part_cfg["column"])
            _check_column(
                p_col,
                semantic_type=None,
                asset_label=f"partition:{entity_name}.{p_col}",
                field_name=None,
            )
            snap_part_cols = _extract_partition_cols(snap.partition_info)
            if snap_part_cols and p_col.lower() not in snap_part_cols:
                findings.append(
                    DriftFinding(
                        severity="warning",
                        kind="PARTITION_CHANGED",
                        domain=domain,
                        entity=str(entity_name),
                        table=raw_table,
                        column=p_col,
                        message=(
                            f"Modeled partition column '{p_col}' is not in detected "
                            f"warehouse partitions ({', '.join(sorted(snap_part_cols))})."
                        ),
                        expected=p_col,
                        actual=", ".join(sorted(snap_part_cols)),
                        impacted_assets=[f"entity:{entity_name}", f"partition:{entity_name}.{p_col}"],
                    )
                )

        # Inform about newly added unmodeled columns
        for col_spec in snap.columns_json:
            if col_spec.name.lower() not in referenced_cols:
                findings.append(
                    DriftFinding(
                        severity="info",
                        kind="NEW_COLUMN",
                        domain=domain,
                        entity=str(entity_name),
                        table=raw_table,
                        column=col_spec.name,
                        message=f"New unmodeled column '{col_spec.name}' ({col_spec.type}) detected in '{raw_table}'.",
                        expected=None,
                        actual=col_spec.type,
                        impacted_assets=[f"entity:{entity_name}"],
                    )
                )

    return findings


def build_drift_report(
    domain_irs: Mapping[str, Mapping[str, Any]],
    snapshots: Sequence[StoredTableSnapshot],
) -> DriftReport:
    """Build an aggregated DriftReport across one or more domains."""
    all_findings: list[DriftFinding] = []
    for domain_name in sorted(domain_irs.keys()):
        all_findings.extend(
            detect_domain_drift(domain_name, domain_irs[domain_name], snapshots)
        )
    severity_rank = {"breaking": 0, "warning": 1, "info": 2}
    all_findings.sort(
        key=lambda f: (severity_rank[f.severity], f.domain, f.entity, f.column or "")
    )
    return DriftReport(
        domains=sorted(domain_irs.keys()),
        breaking_count=sum(1 for f in all_findings if f.severity == "breaking"),
        warning_count=sum(1 for f in all_findings if f.severity == "warning"),
        info_count=sum(1 for f in all_findings if f.severity == "info"),
        findings=all_findings,
    )


__all__ = [
    "DriftFinding",
    "DriftKind",
    "DriftReport",
    "DriftSeverity",
    "build_drift_report",
    "detect_domain_drift",
]
