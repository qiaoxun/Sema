from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.domain.validator import StaticModelValidator
from semantic_layer.domain.yaml_loader import YAMLSyntaxValidationError
from semantic_layer.storage.publisher import _load_yaml_files

_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]+")


def _slug_ident(raw: str, fallback: str = "promoted_metric") -> str:
    cleaned = _IDENT_RE.sub("_", raw.strip().lower()).strip("_")
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        cleaned = f"m_{cleaned}"
    return cleaned


def _format_filter_expr(flt: Mapping[str, Any]) -> str | None:
    field = str(flt.get("field") or "").strip()
    op = str(flt.get("operator") or "").strip().lower()
    if not field:
        return None
    if op == "is_null":
        return f"{field} IS NULL"
    if op == "is_not_null":
        return f"{field} IS NOT NULL"
    value = flt.get("value")
    if value is None:
        return None

    def _lit(v: Any) -> str:
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, (int, float)):
            return str(v)
        escaped = str(v).replace("'", "''")
        return f"'{escaped}'"

    op_map = {
        "eq": "=",
        "neq": "!=",
        "gt": ">",
        "gte": ">=",
        "lt": "<",
        "lte": "<=",
        "like": "LIKE",
    }
    if op in op_map:
        return f"{field} {op_map[op]} {_lit(value)}"
    if op in {"in", "not_in"} and isinstance(value, list) and value:
        sql_op = "IN" if op == "in" else "NOT IN"
        return f"{field} {sql_op} ({', '.join(_lit(v) for v in value)})"
    if op == "between" and isinstance(value, list) and len(value) == 2:
        return f"{field} BETWEEN {_lit(value[0])} AND {_lit(value[1])}"
    return None


def _agg_expression(agg: Mapping[str, Any]) -> str:
    func = str(agg.get("function") or "sum").strip().lower()
    field = agg.get("field")
    if func == "count_rows":
        return "COUNT(1)"
    if not field:
        return "COUNT(1)"
    if func == "count_distinct":
        return f"COUNT(DISTINCT {field})"
    sql_func = func.upper()
    return f"{sql_func}({field})"


class PromotionPreview(BaseModel):
    """Synthesized governed YAML asset snippet and merged bundle validation preview."""

    model_config = ConfigDict(frozen=True)

    domain: str
    metric_name: str
    metric_definition: dict[str, Any]
    verified_query_definition: dict[str, Any] | None = None
    merged_files: dict[str, str] = Field(default_factory=dict)
    snippet_yaml: str
    validation: dict[str, Any]


def synthesize_promotion(
    *,
    domain: str,
    existing_files: Mapping[str, str],
    sample_dsl: Mapping[str, Any],
    metric_name: str | None = None,
    display_name: str | None = None,
    description: str | None = None,
    question: str | None = None,
    include_verified_query: bool = True,
) -> PromotionPreview:
    """Turn an exploratory query DSL into governed metric & verified_query YAML drafts."""
    root_entity = str(sample_dsl.get("root_entity") or "").strip()
    if "." in root_entity:
        root_entity = root_entity.split(".", 1)[-1]
    aggs = sample_dsl.get("aggregations") or []
    if not isinstance(aggs, list) or not aggs or not isinstance(aggs[0], Mapping):
        raise ValueError("sample_dsl must contain at least one aggregation definition.")

    primary_agg = aggs[0]
    expr = _agg_expression(primary_agg)
    raw_agg_filters = primary_agg.get("filters") or []
    sql_filters = [
        rendered
        for flt in raw_agg_filters
        if isinstance(flt, Mapping) and (rendered := _format_filter_expr(flt)) is not None
    ]

    default_name = _slug_ident(
        f"{primary_agg.get('function', 'agg')}_{primary_agg.get('field') or root_entity}"
    )
    resolved_metric_name = _slug_ident(metric_name or default_name, fallback=default_name)

    metric_def: dict[str, Any] = {
        "name": resolved_metric_name,
        "display_name": display_name or f"Promoted {resolved_metric_name}",
        "type": "derived" if sql_filters else "atomic",
        "entity": root_entity,
        "description": description or "Promoted from repeated exploratory queries; review before publishing.",
    }
    if sql_filters:
        metric_def["base_expression"] = expr
        metric_def["filters"] = sql_filters
    else:
        metric_def["expression"] = expr

    vq_def: dict[str, Any] | None = None
    if include_verified_query:
        dsl_example: dict[str, Any] = {
            "domain": domain,
            "metrics": [resolved_metric_name],
        }
        dims = sample_dsl.get("dimensions")
        if isinstance(dims, list) and dims:
            dsl_example["dimensions"] = [str(d) for d in dims]
        td = sample_dsl.get("time_dimension")
        if isinstance(td, Mapping) and td.get("name"):
            td_entry: dict[str, Any] = {
                "name": str(td["name"]),
                "granularity": str(td.get("granularity") or "none"),
            }
            if isinstance(td.get("date_range"), list) and len(td["date_range"]) == 2:
                td_entry["date_range"] = [str(td["date_range"][0]), str(td["date_range"][1])]
            dsl_example["time_dimension"] = td_entry
        if isinstance(sample_dsl.get("limit"), int):
            dsl_example["limit"] = sample_dsl["limit"]
        vq_def = {
            "id": f"vq_{resolved_metric_name}",
            "question": question or f"Query {display_name or resolved_metric_name}",
            "dsl": dsl_example,
        }

    # Merge into the primary YAML file containing metrics (or first file in bundle).
    merged_files = dict(existing_files)
    target_path = next(
        (path for path in sorted(merged_files.keys()) if path.endswith((".yaml", ".yml"))),
        f"{domain}.yaml",
    )
    raw_doc = merged_files.get(target_path, "")
    parsed_doc = yaml.safe_load(raw_doc) if raw_doc.strip() else {}
    if not isinstance(parsed_doc, dict):
        parsed_doc = {}

    metrics_list = list(parsed_doc.get("metrics") or [])
    if any(isinstance(m, Mapping) and m.get("name") == resolved_metric_name for m in metrics_list):
        raise ValueError(
            f"Metric '{resolved_metric_name}' already exists in domain '{domain}'."
        )
    metrics_list.append(metric_def)
    parsed_doc["metrics"] = metrics_list

    if vq_def is not None:
        vq_list = list(parsed_doc.get("verified_queries") or [])
        vq_list.append(vq_def)
        parsed_doc["verified_queries"] = vq_list

    merged_files[target_path] = yaml.safe_dump(
        parsed_doc, allow_unicode=True, sort_keys=False
    )

    snippet_payload: dict[str, Any] = {"metrics": [metric_def]}
    if vq_def is not None:
        snippet_payload["verified_queries"] = [vq_def]
    snippet_yaml = yaml.safe_dump(snippet_payload, allow_unicode=True, sort_keys=False)

    try:
        loaded = _load_yaml_files(merged_files)
        validation = StaticModelValidator().validate(loaded).to_dict()
    except YAMLSyntaxValidationError as exc:
        validation = {
            "valid": False,
            "issues": [
                {
                    "rule_id": "VAL-001",
                    "severity": "ERROR",
                    "message": exc.message,
                    "file_path": exc.file_path,
                    "line": exc.line,
                }
            ],
        }

    return PromotionPreview(
        domain=domain,
        metric_name=resolved_metric_name,
        metric_definition=metric_def,
        verified_query_definition=vq_def,
        merged_files=merged_files,
        snippet_yaml=snippet_yaml,
        validation=validation,
    )


__all__ = ["PromotionPreview", "synthesize_promotion"]
