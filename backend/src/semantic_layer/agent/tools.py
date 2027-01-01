"""Compact tool schemas and in-process dispatch from the agent loop to AgentToolService."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from semantic_layer.api.mcp_server import redact_sql_response
from semantic_layer.auth.context import CallerContext
from semantic_layer.domain.dsl_schema import SemanticQueryDSL
from semantic_layer.retrieval.models import (
    ExplainQueryLineageRequest,
    GetModelDetailsRequest,
    LookupDimensionValuesRequest,
    SearchAssetsRequest,
)
from semantic_layer.service.agent_service import AgentServiceError, AgentToolService

_logger = logging.getLogger(__name__)

ToolName = Literal[
    "search_semantic_assets",
    "get_model_details",
    "lookup_dimension_values",
    "execute_semantic_query",
    "execute_exploratory_query",
    "explain_query_lineage",
]

TOOL_NAMES: tuple[str, ...] = (
    "search_semantic_assets",
    "get_model_details",
    "lookup_dimension_values",
    "execute_semantic_query",
    "execute_exploratory_query",
    "explain_query_lineage",
)

_LLM_RESULT_CHAR_BUDGET = 48_000

_FILTER_OPERATORS = ["eq", "neq", "in", "not_in", "gt", "gte", "lt", "lte", "between", "like", "is_null", "is_not_null"]
_TIME_GRANULARITIES = ["none", "raw", "hour", "day", "week", "month", "quarter", "year"]
_AGG_FUNCTIONS = ["count_rows", "count_non_null", "count_distinct", "sum", "avg", "min", "max"]
_HAVING_OPERATORS = ["eq", "neq", "gt", "gte", "lt", "lte", "between"]

_FILTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "field": {"type": "string", "description": "Dimension name, optionally role-qualified as entity.field."},
        "operator": {"type": "string", "enum": _FILTER_OPERATORS},
        "value": {"description": "Scalar, list for in/not_in, [low, high] for between; omit for is_null/is_not_null."},
        "scope_entity": {"type": "string", "description": "Required for an unshared dimension in a multi-grain query."},
    },
    "required": ["field", "operator"],
    "additionalProperties": False,
}
_TIME_DIMENSION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "granularity": {"type": "string", "enum": _TIME_GRANULARITIES},
        "date_range": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 2,
            "description": "Inclusive [start, end] as YYYY-MM-DD.",
        },
    },
    "required": ["name"],
    "additionalProperties": False,
}
_ORDER_BY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "field": {"type": "string"},
        "direction": {"type": "string", "enum": ["asc", "desc"]},
    },
    "required": ["field", "direction"],
    "additionalProperties": False,
}
_JOIN_HINTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Optional entity -> relationship name hints to resolve ambiguous join paths.",
    "additionalProperties": {"type": "string"},
}

TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "search_semantic_assets",
            "description": "Hybrid search over entities, metrics, glossary terms, and verified queries. Always the first step.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural-language intent or keywords."},
                    "domain": {"type": "string", "description": "Optional domain to restrict the search."},
                    "asset_types": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["entity", "metric", "glossary", "verified_query"]},
                    },
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_model_details",
            "description": "Full definitions for entities and metrics: dimensions, role-qualified relationships, partition requirements, caveats, and exploratory capabilities.",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_names": {"type": "array", "items": {"type": "string"}},
                    "metric_names": {"type": "array", "items": {"type": "string"}},
                    "domain": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_dimension_values",
            "description": "Resolve a spoken business term (e.g. a region or status name) to the physical dimension value used in filters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity": {"type": "string"},
                    "dimension": {"type": "string"},
                    "keyword": {"type": "string", "maxLength": 200},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "domain": {"type": "string"},
                },
                "required": ["entity", "dimension"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_semantic_query",
            "description": "Compile and execute a governed-metric SemanticQueryDSL query. Returns rows, columns, lineage_summary, and query_id. Supports dry_run.",
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string"},
                    "metrics": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
                    "dimensions": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                    "time_dimension": _TIME_DIMENSION_SCHEMA,
                    "filters": {"type": "array", "items": _FILTER_SCHEMA, "maxItems": 50},
                    "join_hints": _JOIN_HINTS_SCHEMA,
                    "unshared_dimension_mode": {"type": "string", "enum": ["reject", "null_pad", "broadcast"]},
                    "order_by": {"type": "array", "items": _ORDER_BY_SCHEMA},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["metrics"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_exploratory_query",
            "description": "Ad hoc aggregation over one published root entity when no governed metric fits. Results are UNVERIFIED. Requires a purpose block. Supports dry_run.",
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string"},
                    "root_entity": {"type": "string"},
                    "purpose": {
                        "type": "object",
                        "properties": {
                            "user_question": {"type": "string"},
                            "reason": {"type": "string", "description": "Why no governed metric answers the question."},
                            "considered_metrics": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                        },
                        "required": ["user_question", "reason", "considered_metrics"],
                        "additionalProperties": False,
                    },
                    "aggregations": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "items": {
                            "type": "object",
                            "properties": {
                                "function": {"type": "string", "enum": _AGG_FUNCTIONS},
                                "field": {"type": "string", "description": "Root-entity measure or dimension; forbidden for count_rows."},
                                "alias": {"type": "string", "description": "SQL-safe unique output name.", "pattern": "^[A-Za-z_][A-Za-z0-9_]{0,62}$"},
                                "filters": {"type": "array", "items": _FILTER_SCHEMA, "maxItems": 20},
                            },
                            "required": ["function", "alias"],
                            "additionalProperties": False,
                        },
                    },
                    "dimensions": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                    "time_dimension": _TIME_DIMENSION_SCHEMA,
                    "filters": {"type": "array", "items": _FILTER_SCHEMA, "maxItems": 50},
                    "having": {
                        "type": "array",
                        "maxItems": 20,
                        "items": {
                            "type": "object",
                            "properties": {
                                "field": {"type": "string", "description": "An aggregation alias requested in this query."},
                                "operator": {"type": "string", "enum": _HAVING_OPERATORS},
                                "value": {},
                            },
                            "required": ["field", "operator"],
                            "additionalProperties": False,
                        },
                    },
                    "join_hints": _JOIN_HINTS_SCHEMA,
                    "order_by": {"type": "array", "items": _ORDER_BY_SCHEMA},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
                    "dry_run": {"type": "boolean"},
                },
                "required": ["domain", "root_entity", "purpose", "aggregations"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "explain_query_lineage",
            "description": "Physical tables, metric formulas, applied filters, and redacted SQL for a past query_id.",
            "parameters": {
                "type": "object",
                "properties": {"query_id": {"type": "string", "minLength": 1}},
                "required": ["query_id"],
                "additionalProperties": False,
            },
        },
    },
)

_REQUEST_MODELS: dict[str, type[BaseModel]] = {
    "search_semantic_assets": SearchAssetsRequest,
    "get_model_details": GetModelDetailsRequest,
    "lookup_dimension_values": LookupDimensionValuesRequest,
    "execute_semantic_query": SemanticQueryDSL,
    "explain_query_lineage": ExplainQueryLineageRequest,
}

_TOOL_HANDLERS: dict[str, Callable[[AgentToolService, BaseModel, CallerContext], Awaitable[BaseModel]]] = {
    "search_semantic_assets": lambda svc, req, caller: svc.search_semantic_assets(req, caller),  # type: ignore[arg-type]
    "get_model_details": lambda svc, req, caller: svc.get_model_details(req, caller),  # type: ignore[arg-type]
    "lookup_dimension_values": lambda svc, req, caller: svc.lookup_dimension_values(req, caller),  # type: ignore[arg-type]
    "execute_semantic_query": lambda svc, req, caller: svc.execute_semantic_query(req, caller),  # type: ignore[arg-type]
    "explain_query_lineage": lambda svc, req, caller: svc.explain_query_lineage(req, caller),  # type: ignore[arg-type]
}


@dataclass(slots=True)
class ToolOutcome:
    """Result of one agent-executed tool call, split into client and model-facing payloads."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    status: Literal["success", "error"] = "success"
    error_code: str | None = None
    duration_ms: int = 0
    query_id: str | None = None
    client_result: dict[str, Any] = field(default_factory=dict)
    llm_result: dict[str, Any] = field(default_factory=dict)
    llm_rows_shown: int | None = None


def cap_tool_result(
    payload: Any,
    row_cap: int,
    *,
    char_budget: int = _LLM_RESULT_CHAR_BUDGET,
) -> tuple[Any, int | None]:
    """Bound the rows and serialized size a tool result contributes to the model context."""
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        return payload, None
    rows = payload["rows"]
    shown = min(len(rows), row_cap)

    def build(count: int) -> dict[str, Any]:
        return {
            **payload,
            "rows": rows[:count],
            "llm_rows_shown": count,
            "rows_truncated_for_llm": count < len(rows),
        }

    capped = build(shown)
    while shown > 0 and len(json.dumps(capped, default=str)) > char_budget:
        shown = shown // 2 if shown > 1 else 0
        capped = build(shown)
    return capped, shown


def _error_outcome(
    *,
    name: str,
    arguments: dict[str, Any],
    error: AgentServiceError,
    caller: CallerContext,
    started: float,
) -> ToolOutcome:
    envelope = redact_sql_response(error.to_dict(), can_view_compiled_sql=caller.can_view_compiled_sql)
    return ToolOutcome(
        name=name,
        arguments=arguments,
        status="error",
        error_code=error.error_code,
        duration_ms=int((time.perf_counter() - started) * 1000),
        client_result=envelope,
        llm_result=envelope,
    )


async def execute_tool(
    name: str,
    arguments: Any,
    *,
    service: AgentToolService,
    caller: CallerContext,
    dry_run_override: bool,
    row_cap: int,
) -> ToolOutcome:
    """Run one tool in-process as the caller and return client/model-facing payloads."""
    started = time.perf_counter()
    safe_arguments = dict(arguments) if isinstance(arguments, Mapping) else {}
    if name not in TOOL_NAMES:
        return _error_outcome(
            name=name,
            arguments=safe_arguments,
            error=AgentServiceError.sanitized(
                error_code="UNKNOWN_TOOL",
                http_status=422,
                retryable_by_agent=True,
                message=f"Unknown tool '{name}'.",
                details={"known_tools": list(TOOL_NAMES)},
                suggested_fix="Call one of the declared tools.",
                trace_id=caller.trace_id,
            ),
            caller=caller,
            started=started,
        )

    try:
        if name == "execute_exploratory_query":
            # The exploratory service validates and audits the raw mapping itself.
            payload = dict(safe_arguments)
            if dry_run_override:
                payload["dry_run"] = True
            response = await service.execute_exploratory_query(payload, caller)
        else:
            data = dict(safe_arguments)
            if dry_run_override and name == "execute_semantic_query":
                data["dry_run"] = True
            request = _REQUEST_MODELS[name].model_validate(data)
            response = await _TOOL_HANDLERS[name](service, request, caller)
    except AgentServiceError as exc:
        return _error_outcome(name=name, arguments=safe_arguments, error=exc, caller=caller, started=started)
    except ValidationError as exc:
        safe_errors = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": str(err.get("msg", "")),
                "type": str(err.get("type", "")),
            }
            for err in exc.errors(include_url=False, include_input=False)
        ]
        return _error_outcome(
            name=name,
            arguments=safe_arguments,
            error=AgentServiceError.sanitized(
                error_code="INVALID_REQUEST",
                http_status=422,
                retryable_by_agent=True,
                message=f"Arguments for '{name}' failed validation.",
                details={"validation_errors": safe_errors},
                suggested_fix="Fix the listed argument fields and call the tool again.",
                trace_id=caller.trace_id,
            ),
            caller=caller,
            started=started,
        )
    except Exception as exc:  # noqa: BLE001 — a tool crash must surface to the model as a self-healing error
        _logger.warning(
            "agent_tool_unexpected_error",
            extra={"tool": name, "error_type": type(exc).__name__},
        )
        return _error_outcome(
            name=name,
            arguments=safe_arguments,
            error=AgentServiceError.sanitized(
                error_code="AGENT_TOOL_FAILURE",
                http_status=502,
                retryable_by_agent=True,
                message=f"Tool '{name}' failed unexpectedly.",
                details={"error_type": type(exc).__name__},
                suggested_fix="Retry once; if it keeps failing, explain the problem to the user.",
                trace_id=caller.trace_id,
            ),
            caller=caller,
            started=started,
        )

    payload = response.model_dump(mode="json")
    client_result = redact_sql_response(payload, can_view_compiled_sql=caller.can_view_compiled_sql)
    llm_result, shown = cap_tool_result(client_result, row_cap)
    return ToolOutcome(
        name=name,
        arguments=safe_arguments,
        status="success",
        duration_ms=int((time.perf_counter() - started) * 1000),
        query_id=client_result.get("query_id") if isinstance(client_result, dict) else None,
        client_result=client_result,
        llm_result=llm_result,
        llm_rows_shown=shown,
    )


__all__ = [
    "TOOL_NAMES",
    "TOOL_SCHEMAS",
    "ToolName",
    "ToolOutcome",
    "cap_tool_result",
    "execute_tool",
]
