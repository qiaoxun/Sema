from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlglot import exp, parse_one

from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.cte_builder import _virtual_view_cte_name
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.compiler.exploratory_pipeline import ExploratoryCompilerPipeline
from semantic_layer.compiler.exploratory_validator import ExploratoryQueryValidator
from semantic_layer.compiler.pipeline import CompiledQuery, CompilerPipeline
from semantic_layer.compute import ComputeExecutor
from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    SelfHealingError,
    SemanticQueryDSL,
)
from semantic_layer.domain.dsl_validator import DSLValidator
from semantic_layer.domain.exploratory_dsl import ExploratoryQueryDSL
from semantic_layer.domain.ir import DomainIR, EntityIR
from semantic_layer.execution.executor import (
    AsyncSQLAdapter,
    QueryExecutor,
    QueryTimeoutError,
    ReadOnlyViolation,
)
from semantic_layer.observability import (
    COMPILE_DURATION_SECONDS,
    EXPLORATORY_QUERY_ATTEMPTS_TOTAL,
    GUARDRAIL_BLOCKS_TOTAL,
    RETRIEVAL_DURATION_SECONDS,
    guardrail_rule_for_error_code,
    trace_span,
)
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.model_details import (
    DomainIRResolver,
    ModelDetailsService,
    suggest_close_matches,
)
from semantic_layer.retrieval.models import (
    AgentToolErrorPayload,
    ExecuteExploratoryQueryResponse,
    ExecuteSemanticQueryResponse,
    ExplainQueryLineageRequest,
    ExplainQueryLineageResponse,
    ExploratoryLineageSummaryModel,
    ExploratoryNormalizedQueryModel,
    ExploratoryOutputColumnModel,
    GetModelDetailsRequest,
    GetModelDetailsResponse,
    LineageSummaryModel,
    LookupDimensionValuesRequest,
    LookupDimensionValuesResponse,
    OutputColumnModel,
    SearchAssetsRequest,
    SearchAssetsResponse,
)
from semantic_layer.retrieval.search import HybridSearchService
from semantic_layer.storage.ir_cache import DomainIRCache

_logger = logging.getLogger(__name__)
_T = TypeVar("_T")

AuditStatus = Literal[
    "success",
    "blocked",
    "validation_error",
    "timeout",
    "db_error",
    "rate_limited",
]

_SENSITIVE_KEYS = frozenset(
    {
        "tenant_id",
        "user_id",
        "roles",
        "org_scopes",
        "authorization",
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "api_key",
        "dsn",
        "connection_string",
        "credentials",
        "sql",
        "compiled_sql",
        "lineage_sql",
        "query_sql",
        "raw_sql",
        "claims",
    }
)
_DSN_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s'\"<>]+", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"\b(?:password|passwd|pwd|secret|token|api_key|dsn)\s*[:=]\s*[^\s,;'\"]+",
    re.IGNORECASE,
)
_SQL_STATEMENT_RE = re.compile(
    r"\b(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE|SET|KILL|CREATE|ALTER|DROP|"
    r"TRUNCATE|GRANT|REVOKE|CALL|EXPLAIN|SHOW|DESCRIBE)\b",
    re.IGNORECASE,
)
_SQL_SYNTAX_RE = re.compile(
    r"(?:\s|^)(?:FROM|INTO|TABLE|DATABASE|SCHEMA|VIEW|WHERE|JOIN|SET|VALUES|USING|ON|;)",
    re.IGNORECASE,
)


def _looks_like_sql(value: str) -> bool:
    return bool(_SQL_STATEMENT_RE.search(value)) and bool(_SQL_SYNTAX_RE.search(value))


def _sanitize_text(value: str) -> str:
    """Strip DSNs, inline secret assignments, and raw SQL from strings."""
    cleaned = _DSN_RE.sub("<redacted_dsn>", value)
    cleaned = _SECRET_KV_RE.sub("<redacted>", cleaned)
    if _looks_like_sql(cleaned):
        return "<redacted_sql>"
    return cleaned


def _sanitize_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively remove credentials, auth claims, and raw SQL from payloads."""
    sanitized: dict[str, Any] = {}
    for raw_key, value in data.items():
        key = str(raw_key)
        key_lower = key.casefold()
        if key_lower in _SENSITIVE_KEYS or key_lower.endswith("_sql"):
            continue
        sanitized[key] = _sanitize_value(value)
    return sanitized


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _sanitize_mapping(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, str):
        return _sanitize_text(value)
    return value


def _fingerprint_shape(value: Any) -> Any:
    """Normalize a payload to a stable structure without retaining input values."""
    if isinstance(value, Mapping):
        return {str(key): _fingerprint_shape(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_fingerprint_shape(item) for item in value]
    if value is None:
        return "null"
    return type(value).__name__


def _request_fingerprint(payload: Mapping[str, Any]) -> str:
    """Return a stable fingerprint of request structure, never request values."""
    canonical = json.dumps(
        _fingerprint_shape(payload), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _semantic_exploratory_fingerprint(dsl: ExploratoryQueryDSL) -> str:
    """Return a value-free semantic fingerprint of a validated exploratory DSL."""
    semantic_shape = {
        "domain": dsl.domain,
        "root_entity": dsl.root_entity,
        "aggregations": sorted(
            (
                {
                    "function": agg.function,
                    "field": agg.field,
                    "filters": sorted(
                        ({"field": flt.field, "operator": flt.operator} for flt in agg.filters),
                        key=lambda item: (item["field"], item["operator"]),
                    ),
                }
                for agg in dsl.aggregations
            ),
            key=lambda item: (item["function"], item["field"] or "", json.dumps(item["filters"], sort_keys=True)),
        ),
        "dimensions": sorted(dsl.dimensions),
        "time_dimension": (
            {
                "name": dsl.time_dimension.name,
                "granularity": dsl.time_dimension.granularity,
            }
            if dsl.time_dimension is not None
            else None
        ),
        "filters": sorted(
            ({"field": flt.field, "operator": flt.operator} for flt in dsl.filters),
            key=lambda item: (item["field"], item["operator"]),
        ),
        "having": sorted(
            ({"field": flt.field, "operator": flt.operator} for flt in dsl.having),
            key=lambda item: (item["field"], item["operator"]),
        ),
    }
    canonical = json.dumps(semantic_shape, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AgentServiceError(Exception):
    """Unified service error carrying a SelfHealingError payload + trace_id."""

    def __init__(self, error: AgentToolErrorPayload) -> None:
        self.error = error
        super().__init__(error.message)

    @property
    def http_status(self) -> int:
        return self.error.http_status

    @property
    def error_code(self) -> str:
        return self.error.error_code

    def to_dict(self) -> dict[str, Any]:
        """Serialize error payload into a JSON-compatible dictionary."""
        return self.error.to_dict()

    def to_http_exception(self) -> HTTPException:
        """Convert to a FastAPI HTTPException preserving status and error payload."""
        return HTTPException(status_code=self.http_status, detail=self.to_dict())

    @classmethod
    def from_dsl_error(
        cls,
        exc: DSLValidationError,
        *,
        trace_id: str,
    ) -> AgentServiceError:
        """Normalize a DSLValidationError into an AgentServiceError with trace_id."""
        err = exc.error
        sanitized_details = _sanitize_mapping(err.details)
        return cls(
            AgentToolErrorPayload(
                error_code=err.error_code,
                http_status=err.http_status,
                retryable_by_agent=err.retryable_by_agent,
                message=_sanitize_text(err.message),
                details=sanitized_details,
                suggested_fix=_sanitize_text(err.suggested_fix),
                trace_id=trace_id,
            )
        )

    @classmethod
    def sanitized(
        cls,
        *,
        error_code: str,
        http_status: int,
        retryable_by_agent: bool,
        message: str,
        trace_id: str,
        details: Mapping[str, Any] | None = None,
        suggested_fix: str = "",
    ) -> AgentServiceError:
        """Construct an AgentServiceError with sanitized message and details."""
        return cls(
            AgentToolErrorPayload(
                error_code=error_code,
                http_status=http_status,
                retryable_by_agent=retryable_by_agent,
                message=_sanitize_text(message),
                details=_sanitize_mapping(details or {}),
                suggested_fix=_sanitize_text(suggested_fix),
                trace_id=trace_id,
            )
        )


class AuditEvent(BaseModel):
    """Redacted execution audit record emitted to AuditSink."""

    model_config = ConfigDict(frozen=True)

    query_id: str
    trace_id: str
    tenant_id: str
    user_id: str
    tool_name: str
    domain_name: str | None = None
    datasource: str | None = None
    request_payload: dict[str, Any] = Field(default_factory=dict)
    request_fingerprint: str | None = None
    compiled_sql: str | None = None
    lineage_metadata: dict[str, Any] = Field(default_factory=dict)
    status: AuditStatus
    error_code: str | None = None
    compile_ms: int | None = None
    exec_ms: int | None = None
    row_count: int | None = None
    is_truncated: bool | None = None


@runtime_checkable
class AuditSink(Protocol):
    """Async sink for recording redacted agent tool audit events."""

    async def record(self, event: AuditEvent) -> None: ...


@runtime_checkable
class AuditQueryStore(Protocol):
    """Read store supporting tenant-scoped single-query lineage lookups."""

    async def get_by_query_id(
        self,
        query_id: str,
        *,
        caller: CallerContext,
        is_platform_admin: bool = False,
        include_compiled_sql: bool = True,
    ) -> Any | None: ...


def _extract_physical_tables(
    sql_text: str | None,
    *,
    ast: exp.Expression | None = None,
    dialect: str | None = None,
) -> list[str]:
    """Extract referenced physical table identifiers excluding CTE aliases."""
    expr: exp.Expression | None = ast
    if expr is None and sql_text:
        sg_dialect = "postgres" if dialect == "postgresql" else dialect
        try:
            expr = parse_one(sql_text, read=sg_dialect) if sg_dialect else parse_one(sql_text)
        except Exception:  # noqa: BLE001 — fallback gracefully if SQL dialect parse fails
            return []
    if expr is None:
        return []
    cte_names = {
        cte.alias_or_name.lower()
        for cte in expr.find_all(exp.CTE)
        if cte.alias_or_name
    }
    tables: set[str] = set()
    for table in expr.find_all(exp.Table):
        name = table.name
        if not name:
            continue
        if not table.db and not table.catalog and name.lower() in cte_names:
            continue
        parts = [p for p in (table.catalog, table.db, name) if p]
        tables.add(".".join(parts))
    return sorted(tables)


class NoopAuditSink:
    """Default no-op AuditSink when external audit persistence is not wired."""

    async def record(self, event: AuditEvent) -> None:
        return None


def _record_guardrail_block(error_code: str) -> None:
    rule = guardrail_rule_for_error_code(error_code)
    if rule is not None:
        GUARDRAIL_BLOCKS_TOTAL.labels(rule=rule).inc()


def _audit_status_for_error(error: AgentToolErrorPayload) -> AuditStatus:
    code = error.error_code
    if code == "RATE_LIMITED" or error.http_status == 429:
        return "rate_limited"
    if code == "QUERY_TIMEOUT" or error.http_status == 504:
        return "timeout"
    if code in {
        "AGENT_LLM_ERROR",
        "AGENT_LLM_UNAVAILABLE",
        "AGENT_TOOL_FAILURE",
        "AGENT_CONVERSATION_UNAVAILABLE",
        "AGENT_RUN_FAILED",
        "AGENT_RUN_CANCELLED",
    }:
        return "db_error"
    if error.http_status == "WAREHOUSE_EXECUTION_ERROR" or error.http_status == 502:
        return "db_error"
    if error.http_status in {401, 403, 404, 501} or code in {
        "TENANT_FORBIDDEN",
        "CONVERSATION_NOT_FOUND",
        "RLS_CONTEXT_MISSING",
        "RLS_CONTEXT_INVALID",
        "RLS_POLICY_MISCONFIGURED",
        "AST_SECURITY_VIOLATION",
        "WAREHOUSE_READONLY_VIOLATION",
        "FEATURE_NOT_AVAILABLE",
        "AGENT_NOT_CONFIGURED",
        "AGENT_ITERATION_LIMIT",
        "AGENT_TOOL_RETRY_LIMIT",
    }:
        return "blocked"
    return "validation_error"


def _table_signature(table_expr: exp.Table) -> tuple[str, str]:
    return (table_expr.db or "", table_expr.name)


def _extract_touched_entities(
    compiled: CompiledQuery,
    dsl: SemanticQueryDSL,
    domain_ir: DomainIR,
) -> list[tuple[str, EntityIR]]:
    """Identify local and imported entities referenced by the compiled query."""
    all_entities: dict[str, EntityIR] = {
        **domain_ir.entities,
        **domain_ir.imported_entities,
    }
    ast_tables = list(compiled.ast.find_all(exp.Table))
    matched: list[tuple[str, EntityIR]] = []
    seen: set[str] = set()

    if ast_tables:
        table_sigs = {_table_signature(tbl) for tbl in ast_tables}
        for entity_key, entity in all_entities.items():
            ps = entity.physical_source
            is_match = False
            if ps is not None and ps.virtual_view:
                is_match = ("", _virtual_view_cte_name(entity_key)) in table_sigs
            elif ps is not None and ps.table:
                is_match = _table_signature(exp.to_table(ps.table)) in table_sigs
            else:
                is_match = ("", entity.name) in table_sigs
            if is_match and entity_key not in seen:
                seen.add(entity_key)
                matched.append((entity_key, entity))
        if matched:
            return matched

    # Fallback for mocked CompilerPipeline outputs without a populated SQLGlot AST.
    for metric_name in dsl.metrics:
        metric = domain_ir.resolve_metric(metric_name)
        seen_metrics: set[str] = set()
        while metric is not None and metric.entity is None and metric.base_metric:
            if metric.base_metric in seen_metrics:
                break
            seen_metrics.add(metric.base_metric)
            metric = domain_ir.resolve_metric(metric.base_metric)
        if metric is None or metric.entity is None:
            continue
        ent_key = domain_ir.resolve_entity_key(metric.entity) or metric.entity
        ent = all_entities.get(ent_key)
        if ent is not None and ent_key not in seen:
            seen.add(ent_key)
            matched.append((ent_key, ent))
    return matched


def _build_applied_filters(
    compiled: CompiledQuery,
    dsl: SemanticQueryDSL,
    domain_ir: DomainIR,
    caller: CallerContext,
) -> list[str]:
    filters = list(compiled.applied_filters)
    seen = set(filters)
    bypassed = {
        (item.get("entity"), item.get("policy"))
        for item in compiled.audit_metadata
        if item.get("action") == "bypassed"
    }
    caller_roles = set(caller.roles)

    for entity_key, entity in _extract_touched_entities(compiled, dsl, domain_ir):
        for policy in entity.rls_policies:
            if (entity_key, policy.name) in bypassed or (
                caller_roles & set(policy.bypass_roles)
            ):
                continue
            rls_entry = f"[RLS] {entity_key}.{policy.column} = '<redacted>'"
            if rls_entry not in seen:
                seen.add(rls_entry)
                filters.append(rls_entry)
    return filters


class AgentToolService:
    """Unified Pydantic service coordinating all 5 Agent tools across REST and MCP."""

    def __init__(
        self,
        *,
        ir_cache: DomainIRCache | None = None,
        ir_resolver: DomainIRResolver | None = None,
        search_service: HybridSearchService | None = None,
        model_details_service: ModelDetailsService | None = None,
        enum_lookup_service: EnumLookupService | None = None,
        compiler_pipeline: CompilerPipeline | None = None,
        exploratory_compiler_pipeline: ExploratoryCompilerPipeline | None = None,
        compute_executor: ComputeExecutor | None = None,
        query_executor: QueryExecutor | None = None,
        adapter_resolver: WarehouseAdapterResolver | None = None,
        audit_sink: AuditSink | None = None,
        audit_query_store: AuditQueryStore | None = None,
        max_limit_rows: int = 5000,
    ) -> None:
        if ir_resolver is None:
            if ir_cache is None:
                raise ValueError("Either ir_cache or ir_resolver must be provided")
            ir_resolver = DomainIRResolver(ir_cache)
        self._ir_cache = ir_cache
        self._ir_resolver = ir_resolver
        self._search_service = search_service
        self._model_details_service = model_details_service or (
            ModelDetailsService(ir_cache) if ir_cache is not None else None
        )
        self._enum_lookup_service = enum_lookup_service or (
            EnumLookupService(ir_cache=ir_cache, adapter_resolver=adapter_resolver)
            if ir_cache is not None
            else None
        )
        self._compiler_pipeline = compiler_pipeline or CompilerPipeline()
        self._exploratory_compiler_pipeline = (
            exploratory_compiler_pipeline or ExploratoryCompilerPipeline()
        )
        self._compute_executor = compute_executor or ComputeExecutor()
        self._query_executor = query_executor or QueryExecutor()
        self._adapter_resolver = adapter_resolver
        self._audit_sink: AuditSink = audit_sink or NoopAuditSink()
        self._audit_query_store = audit_query_store
        self._max_limit_rows = max_limit_rows

    def update_runtime_config(
        self,
        *,
        embedding_client: Any | None,
        w_vec: float,
        w_bm25: float,
        strict_readonly: bool,
    ) -> None:
        """Hot-update search weights/embeddings and strict readonly enforcement."""
        if self._search_service is not None and hasattr(
            self._search_service, "update_runtime_config"
        ):
            self._search_service.update_runtime_config(
                embedding_client=embedding_client,
                w_vec=w_vec,
                w_bm25=w_bm25,
            )
        if self._query_executor is not None:
            self._query_executor.strict_readonly = bool(strict_readonly)

    async def _emit_audit(self, event: AuditEvent) -> None:
        try:
            await self._audit_sink.record(event)
        except Exception as exc:  # noqa: BLE001 - best-effort audit emission must not fail tool calls
            _logger.warning(
                "audit_sink_record_failed",
                extra={
                    "trace_id": event.trace_id,
                    "tool_name": event.tool_name,
                    "error_type": type(exc).__name__,
                },
            )

    def _normalize_error(
        self,
        exc: Exception,
        *,
        trace_id: str,
        datasource: str | None = None,
    ) -> AgentServiceError:
        if isinstance(exc, AgentServiceError):
            return exc
        if isinstance(exc, DSLValidationError):
            return AgentServiceError.from_dsl_error(exc, trace_id=trace_id)
        if isinstance(exc, QueryTimeoutError):
            return AgentServiceError(
                AgentToolErrorPayload(
                    error_code="QUERY_TIMEOUT",
                    http_status=504,
                    retryable_by_agent=True,
                    message="Query execution timed out.",
                    details={
                        **({"datasource": datasource} if datasource else {}),
                        "timeout_seconds": self._query_executor.query_timeout_seconds,
                    },
                    suggested_fix=(
                        "Narrow the date_range, add selective filters, or reduce the row limit."
                    ),
                    trace_id=trace_id,
                )
            )
        if isinstance(exc, ReadOnlyViolation):
            return AgentServiceError(
                AgentToolErrorPayload(
                    error_code="WAREHOUSE_READONLY_VIOLATION",
                    http_status=403,
                    retryable_by_agent=False,
                    message="Datasource credentials failed read-only execution validation.",
                    details={"datasource": datasource} if datasource else {},
                    suggested_fix=(
                        "Contact an administrator to configure read-only warehouse credentials."
                    ),
                    trace_id=trace_id,
                )
            )
        return AgentServiceError(
            AgentToolErrorPayload(
                error_code="WAREHOUSE_EXECUTION_ERROR",
                http_status=502,
                retryable_by_agent=True,
                message="Warehouse query execution failed.",
                details={
                    **({"datasource": datasource} if datasource else {}),
                    "error_type": type(exc).__name__,
                },
                suggested_fix="Retry the query or contact an administrator with the trace_id.",
                trace_id=trace_id,
            )
        )

    def _resolve_domain_for_query(
        self,
        dsl: SemanticQueryDSL,
        caller: CallerContext,
    ) -> DomainIR:
        if dsl.domain is not None:
            return self._ir_resolver.resolve_visible_domains(dsl.domain, caller)[0]

        for metric_name in dsl.metrics:
            self._ir_resolver.check_qualified_domain_access(metric_name, caller)

        visible_irs = self._ir_resolver.resolve_visible_domains(None, caller)
        matching = [
            ir
            for ir in visible_irs
            if all(
                ir.resolve_metric(metric_name) is not None
                for metric_name in dsl.metrics
            )
        ]
        if len(matching) == 1:
            return matching[0]
        if len(matching) > 1:
            candidates = [ir.domain for ir in matching]
            raise DSLValidationError(
                SelfHealingError(
                    error_code="AMBIGUOUS_DOMAIN",
                    http_status=422,
                    retryable_by_agent=True,
                    message=(
                        f"Requested metrics ({', '.join(dsl.metrics)}) match multiple domains: "
                        f"{', '.join(candidates)}."
                    ),
                    details={
                        "metrics": list(dsl.metrics),
                        "candidate_domains": candidates,
                    },
                    suggested_fix=(
                        f"Specify 'domain' explicitly (one of: {', '.join(candidates)})."
                    ),
                )
            )

        missing = [
            m
            for m in dsl.metrics
            if not any(ir.resolve_metric(m) is not None for ir in visible_irs)
        ]
        target = missing[0] if missing else dsl.metrics[0]
        metric_candidates = [
            name
            for ir in visible_irs
            for name in (*ir.metrics.keys(), *(f"{ir.domain}.{k}" for k in ir.metrics))
        ]
        suggestions = suggest_close_matches(target, metric_candidates)
        raise DSLValidationError(
            SelfHealingError(
                error_code="UNKNOWN_METRIC",
                http_status=422,
                retryable_by_agent=True,
                message=(
                    f"Metric '{target}' was not found in any visible domain"
                    if missing
                    else f"No single visible domain defines all requested metrics: {', '.join(dsl.metrics)}."
                ),
                details={
                    "metric": target,
                    "metrics": list(dsl.metrics),
                    "suggested_matches": suggestions,
                },
                suggested_fix=(
                    f"Did you mean: {', '.join(suggestions)}?"
                    if suggestions
                    else "Call get_model_details to inspect available metrics and domains."
                ),
            )
        )

    def _compile_query(
        self,
        dsl: SemanticQueryDSL,
        domain_ir: DomainIR,
        dialect: DialectName,
        caller: CallerContext,
    ) -> CompiledQuery:
        DSLValidator.validate(dsl, domain_ir)
        return self._compiler_pipeline.compile(
            dsl,
            domain_ir,
            dialect=dialect,
            caller_context=caller,
            max_limit_rows=self._max_limit_rows,
        )

    async def _run_delegated_tool(
        self,
        *,
        tool_name: str,
        domain_name: str | None,
        request_payload: dict[str, Any],
        caller: CallerContext,
        service: Any,
        unconfigured_message: str,
        call: Callable[[], Awaitable[_T]],
        row_count_fn: Callable[[_T], int],
    ) -> _T:
        query_id = f"qry_{uuid.uuid4().hex}"
        if service is None:
            err = AgentServiceError.sanitized(
                error_code="FEATURE_NOT_AVAILABLE",
                http_status=501,
                retryable_by_agent=False,
                message=unconfigured_message,
                trace_id=caller.trace_id,
            )
            _record_guardrail_block(err.error_code)
            await self._emit_audit(
                AuditEvent(
                    query_id=query_id,
                    trace_id=caller.trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name=tool_name,
                    domain_name=domain_name,
                    request_payload=request_payload,
                    status=_audit_status_for_error(err.error),
                    error_code=err.error_code,
                )
            )
            raise err
        retrieval_start = time.perf_counter()
        try:
            with trace_span(
                "retrieval",
                trace_id=caller.trace_id,
                attributes={
                    "tool": tool_name,
                    **({"domain": domain_name} if domain_name else {}),
                },
            ):
                response = await call()
        except Exception as exc:
            err = self._normalize_error(exc, trace_id=caller.trace_id)
            _record_guardrail_block(err.error_code)
            await self._emit_audit(
                AuditEvent(
                    query_id=query_id,
                    trace_id=caller.trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name=tool_name,
                    domain_name=domain_name,
                    request_payload=request_payload,
                    status=_audit_status_for_error(err.error),
                    error_code=err.error_code,
                )
            )
            raise err from exc
        finally:
            RETRIEVAL_DURATION_SECONDS.labels(domain=domain_name or "all").observe(
                time.perf_counter() - retrieval_start
            )

        await self._emit_audit(
            AuditEvent(
                query_id=query_id,
                trace_id=caller.trace_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                tool_name=tool_name,
                domain_name=domain_name,
                request_payload=request_payload,
                status="success",
                row_count=row_count_fn(response),
            )
        )
        return response

    async def search_semantic_assets(
        self,
        request: SearchAssetsRequest,
        caller: CallerContext,
    ) -> SearchAssetsResponse:
        """Execute hybrid semantic asset search and normalize errors."""
        return await self._run_delegated_tool(
            tool_name="search_semantic_assets",
            domain_name=request.domain,
            request_payload=_sanitize_mapping(request.model_dump(mode="json")),
            caller=caller,
            service=self._search_service,
            unconfigured_message="Semantic search service is not configured.",
            call=lambda: self._search_service.search(request, caller),  # type: ignore[union-attr]
            row_count_fn=lambda resp: (
                len(resp.entities)
                + len(resp.metrics)
                + len(resp.glossary)
                + len(resp.verified_queries)
            ),
        )

    async def get_model_details(
        self,
        request: GetModelDetailsRequest,
        caller: CallerContext,
    ) -> GetModelDetailsResponse:
        """Fetch tenant-scoped entity and metric details and normalize errors."""
        return await self._run_delegated_tool(
            tool_name="get_model_details",
            domain_name=request.domain,
            request_payload=_sanitize_mapping(request.model_dump(mode="json")),
            caller=caller,
            service=self._model_details_service,
            unconfigured_message="Model details service is not configured.",
            call=lambda: self._model_details_service.get_details(request, caller),  # type: ignore[union-attr]
            row_count_fn=lambda resp: len(resp.entities) + len(resp.metrics),
        )

    async def lookup_dimension_values(
        self,
        request: LookupDimensionValuesRequest,
        caller: CallerContext,
    ) -> LookupDimensionValuesResponse:
        """Resolve dimension enum values via two-tier lookup and normalize errors."""
        return await self._run_delegated_tool(
            tool_name="lookup_dimension_values",
            domain_name=request.domain,
            request_payload=_sanitize_mapping(request.model_dump(mode="json")),
            caller=caller,
            service=self._enum_lookup_service,
            unconfigured_message="Enum lookup service is not configured.",
            call=lambda: self._enum_lookup_service.lookup(request, caller),  # type: ignore[union-attr]
            row_count_fn=lambda resp: len(resp.matches),
        )

    async def execute_exploratory_query(
        self,
        raw_payload: Any,
        caller: CallerContext,
        *,
        body_error: str | None = None,
    ) -> ExecuteExploratoryQueryResponse:
        """Validate, compile, execute, and audit one explicitly unverified aggregate query."""
        query_id = f"qry_{uuid.uuid4().hex}"
        trace_id = caller.trace_id
        payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        sanitized_payload = _sanitize_mapping(payload)
        fingerprint = _request_fingerprint(sanitized_payload)
        domain_name = (
            str(payload["domain"]) if payload.get("domain") is not None else None
        )
        datasource: str | None = None
        dialect: DialectName = "postgresql"
        compile_ms: int | None = None
        exec_ms: int | None = None

        try:
            if body_error is not None:
                raise AgentServiceError.sanitized(
                    error_code="INVALID_EXPLORATORY_DSL",
                    http_status=422,
                    retryable_by_agent=True,
                    message=body_error,
                    details={},
                    suggested_fix="Send a valid JSON object matching ExploratoryQueryDSL.",
                    trace_id=trace_id,
                )
            if not isinstance(raw_payload, Mapping):
                raise AgentServiceError.sanitized(
                    error_code="INVALID_EXPLORATORY_DSL",
                    http_status=422,
                    retryable_by_agent=True,
                    message="Request body must be a JSON object.",
                    details={},
                    suggested_fix="Send a JSON object matching ExploratoryQueryDSL.",
                    trace_id=trace_id,
                )
            try:
                dsl = ExploratoryQueryDSL.model_validate(raw_payload)
            except ValidationError as exc:
                safe_errors = [
                    {
                        "loc": [str(part) for part in err.get("loc", ())],
                        "msg": _sanitize_text(str(err.get("msg", ""))),
                        "type": str(err.get("type", "")),
                    }
                    for err in exc.errors(include_url=False, include_input=False)
                ]
                raise AgentServiceError.sanitized(
                    error_code="INVALID_EXPLORATORY_DSL",
                    http_status=422,
                    retryable_by_agent=True,
                    message="Exploratory query DSL validation failed.",
                    details={"validation_errors": safe_errors},
                    suggested_fix="Fix the exploratory query fields and retry.",
                    trace_id=trace_id,
                ) from exc

            fingerprint = _semantic_exploratory_fingerprint(dsl)
            domain_ir = self._ir_resolver.resolve_visible_domains(dsl.domain, caller)[0]
            domain_name = domain_ir.domain
            datasource = domain_ir.datasource

            compile_start = time.perf_counter()
            try:
                # Authorize and validate against published IR before resolving warehouse adapters.
                validated = ExploratoryQueryValidator.validate(dsl, domain_ir, caller)
                fingerprint = _semantic_exploratory_fingerprint(dsl)
                adapter: AsyncSQLAdapter | None = None
                grants: Iterable[str] | None = None
                if self._adapter_resolver is not None:
                    adapter, dialect, grants = await self._adapter_resolver.resolve_adapter(
                        datasource
                    )
                elif not dsl.dry_run:
                    raise AgentServiceError.sanitized(
                        error_code="WAREHOUSE_EXECUTION_ERROR",
                        http_status=502,
                        retryable_by_agent=False,
                        message="Warehouse adapter resolver is not configured.",
                        details={"datasource": datasource},
                        suggested_fix="Contact an administrator to configure datasource connections.",
                        trace_id=trace_id,
                    )
                with trace_span(
                    "compile",
                    trace_id=trace_id,
                    attributes={"query_type": "exploratory", "dialect": dialect},
                ):
                    compiled = await self._compute_executor.run(
                        self._exploratory_compiler_pipeline.compile,
                        validated,
                        domain_ir,
                        dialect,
                        caller,
                    )
            finally:
                compile_elapsed = time.perf_counter() - compile_start
                COMPILE_DURATION_SECONDS.labels(
                    domain=domain_name or "unknown",
                    dialect=dialect,
                ).observe(compile_elapsed)
                compile_ms = int(compile_elapsed * 1000)
            if dsl.dry_run:
                rows: list[dict[str, Any]] = []
                is_truncated = False
                truncation_reason: str | None = None
                exec_ms = 0
            else:
                assert adapter is not None
                exec_start = time.perf_counter()
                with trace_span(
                    "warehouse_exec",
                    trace_id=trace_id,
                    attributes={"query_type": "exploratory", "dialect": dialect},
                ):
                    result = await self._query_executor.execute(
                        compiled, adapter, grants=grants, datasource_name=datasource
                    )
                exec_ms = int((time.perf_counter() - exec_start) * 1000)
                rows = list(result.get("rows", ()))
                is_truncated = bool(result.get("is_truncated", False))
                truncation_reason = result.get("truncation_reason")

            refs = [*validated.dimensions]
            if validated.time_spec is not None:
                refs.append(validated.time_spec)
            refs.extend(
                item.dimension_ref
                for item in validated.where_filters
                if item.dimension_ref is not None
            )
            refs.extend(
                item.dimension_ref
                for aggregate in validated.aggregations
                for item in aggregate.filters
                if item.dimension_ref is not None
            )
            join_paths = sorted(
                {
                    ".".join((validated.root_entity_key, *ref.role_path))
                    for ref in refs
                    if ref.role_path
                }
            )
            normalized = ExploratoryNormalizedQueryModel(
                root_entity=validated.root_entity_key,
                aggregations=[
                    item.raw.model_dump(mode="json") for item in validated.aggregations
                ],
                dimensions=[item.raw for item in validated.dimensions],
                time_dimension=(
                    dsl.time_dimension.model_dump(mode="json")
                    if dsl.time_dimension
                    else None
                ),
                filters=validated.normalized_filters(),
                having=[
                    item.raw.model_dump(mode="json", exclude={"value"})
                    for item in validated.having
                ],
                order_by=[item.model_dump(mode="json") for item in validated.order_by],
            )
            response = ExecuteExploratoryQueryResponse(
                query_id=query_id,
                trace_id=trace_id,
                dry_run=dsl.dry_run,
                normalized_query=normalized,
                columns=[
                    ExploratoryOutputColumnModel(
                        name=column.name,
                        type=column.type,
                        role=(
                            "aggregation" if column.role == "metric" else column.role
                        ),
                    )
                    for column in compiled.columns
                ],
                rows=rows,
                row_count=len(rows),
                is_truncated=is_truncated,
                truncation_reason=truncation_reason,
                execution_time_ms=exec_ms,
                lineage_summary=ExploratoryLineageSummaryModel(
                    datasource=datasource,
                    root_entity=validated.root_entity_key,
                    join_paths=join_paths,
                    mandatory_filter_policies=list(validated.mandatory_filter_names),
                    caveats=[
                        "This result uses ad hoc aggregations, not governed metrics."
                    ],
                    applied_filters=[
                        item["field"] for item in validated.normalized_filters()
                    ],
                    compiled_sql=compiled.lineage_sql
                    if caller.can_view_compiled_sql
                    else None,
                ),
            )
        except Exception as exc:
            err = self._normalize_error(exc, trace_id=trace_id, datasource=datasource)
            _record_guardrail_block(err.error_code)
            EXPLORATORY_QUERY_ATTEMPTS_TOTAL.labels(
                query_type="exploratory",
                dialect=dialect,
                outcome=_audit_status_for_error(err.error),
            ).inc()
            await self._emit_audit(
                AuditEvent(
                    query_id=query_id,
                    trace_id=trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name="execute_exploratory_query",
                    domain_name=domain_name,
                    datasource=datasource,
                    request_payload=sanitized_payload,
                    request_fingerprint=fingerprint,
                    status=_audit_status_for_error(err.error),
                    error_code=err.error_code,
                    compile_ms=compile_ms,
                    exec_ms=exec_ms,
                )
            )
            raise err from exc

        EXPLORATORY_QUERY_ATTEMPTS_TOTAL.labels(
            query_type="exploratory", dialect=dialect, outcome="success"
        ).inc()
        await self._emit_audit(
            AuditEvent(
                query_id=query_id,
                trace_id=trace_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                tool_name="execute_exploratory_query",
                domain_name=domain_name,
                datasource=datasource,
                request_payload=sanitized_payload,
                request_fingerprint=fingerprint,
                compiled_sql=compiled.sql,
                lineage_metadata={
                    "governance_status": "unverified",
                    "dialect": dialect,
                    "root_entity": validated.root_entity_key,
                    "physical_tables": _extract_physical_tables(
                        compiled.sql, ast=compiled.ast, dialect=dialect
                    ),
                    "join_paths": join_paths,
                    "applied_filters": [
                        item["field"] for item in validated.normalized_filters()
                    ],
                    "mandatory_filter_policies": list(validated.mandatory_filter_names),
                    "caveats": [
                        "This result uses ad hoc aggregations, not governed metrics."
                    ],
                    "dry_run": dsl.dry_run,
                },
                status="success",
                compile_ms=compile_ms,
                exec_ms=exec_ms,
                row_count=response.row_count,
                is_truncated=response.is_truncated,
            )
        )
        return response

    async def execute_semantic_query(
        self,
        dsl: SemanticQueryDSL | dict[str, Any],
        caller: CallerContext,
    ) -> ExecuteSemanticQueryResponse:
        """Validate, compile, optionally execute, redact lineage, and audit a semantic query."""
        query_id = f"qry_{uuid.uuid4().hex}"
        trace_id = caller.trace_id
        raw_payload = (
            dsl.model_dump(mode="json")
            if isinstance(dsl, SemanticQueryDSL)
            else (dict(dsl) if isinstance(dsl, Mapping) else {})
        )
        sanitized_payload = _sanitize_mapping(raw_payload)

        domain_name: str | None = (
            dsl.domain
            if isinstance(dsl, SemanticQueryDSL)
            else (
                str(raw_payload["domain"])
                if raw_payload.get("domain") is not None
                else None
            )
        )
        datasource: str | None = None
        compile_ms: int | None = None
        exec_ms: int | None = None

        try:
            if isinstance(dsl, SemanticQueryDSL):
                dsl_model = dsl
            else:
                try:
                    dsl_model = SemanticQueryDSL.model_validate(dsl)
                except ValidationError as exc:
                    safe_errors = [
                        {
                            "loc": [str(part) for part in err.get("loc", ())],
                            "msg": _sanitize_text(str(err.get("msg", ""))),
                            "type": str(err.get("type", "")),
                        }
                        for err in exc.errors(include_url=False, include_input=False)
                    ]
                    raise AgentServiceError(
                        AgentToolErrorPayload(
                            error_code="INVALID_DSL",
                            http_status=422,
                            retryable_by_agent=True,
                            message="Semantic query DSL validation failed.",
                            details={"validation_errors": safe_errors},
                            suggested_fix=(
                                "Fix the invalid DSL fields (metrics, dimensions, time_dimension, "
                                "filters, order_by, limit) and retry."
                            ),
                            trace_id=trace_id,
                        )
                    ) from exc

            domain_ir = self._resolve_domain_for_query(dsl_model, caller)
            domain_name = domain_ir.domain
            datasource = domain_ir.datasource

            adapter: AsyncSQLAdapter | None = None
            dialect: DialectName = "postgresql"
            grants: Iterable[str] | None = None

            if self._adapter_resolver is not None:
                adapter, dialect, grants = await self._adapter_resolver.resolve_adapter(
                    domain_ir.datasource
                )
            elif not dsl_model.dry_run:
                raise AgentServiceError(
                    AgentToolErrorPayload(
                        error_code="WAREHOUSE_EXECUTION_ERROR",
                        http_status=502,
                        retryable_by_agent=False,
                        message="Warehouse adapter resolver is not configured.",
                        details={"datasource": domain_ir.datasource},
                        suggested_fix="Contact an administrator to configure datasource connections.",
                        trace_id=trace_id,
                    )
                )

            compile_start = time.perf_counter()
            try:
                with trace_span(
                    "compile",
                    trace_id=trace_id,
                    attributes={
                        "domain": domain_name,
                        "dialect": dialect,
                        "datasource": datasource,
                    },
                ):
                    compiled = await self._compute_executor.run(
                        self._compile_query,
                        dsl_model,
                        domain_ir,
                        dialect,
                        caller,
                    )
            finally:
                compile_elapsed = time.perf_counter() - compile_start
                COMPILE_DURATION_SECONDS.labels(
                    domain=domain_name,
                    dialect=dialect,
                ).observe(compile_elapsed)
                compile_ms = int(compile_elapsed * 1000)
            if dsl_model.dry_run:
                rows: list[dict[str, Any]] = []
                row_count = 0
                is_truncated = False
                truncation_reason: str | None = None
                exec_ms = 0
            else:
                assert adapter is not None
                exec_start = time.perf_counter()
                with trace_span(
                    "warehouse_exec",
                    trace_id=trace_id,
                    attributes={
                        "domain": domain_name,
                        "dialect": dialect,
                        "datasource": datasource,
                    },
                ):
                    result = await self._query_executor.execute(
                        compiled,
                        adapter,
                        grants=grants,
                        datasource_name=datasource,
                    )
                exec_ms = int((time.perf_counter() - exec_start) * 1000)
                rows = list(result.get("rows", ()))
                row_count = len(rows)
                is_truncated = bool(result.get("is_truncated", False))
                truncation_reason = result.get("truncation_reason")

            applied_filters = _build_applied_filters(
                compiled, dsl_model, domain_ir, caller
            )
            columns = [
                OutputColumnModel(
                    name=col.name,
                    type=col.type,
                    role=col.role,
                    non_additive=col.non_additive,
                )
                for col in compiled.columns
            ]
            lineage_summary = LineageSummaryModel(
                datasource=domain_ir.datasource,
                applied_filters=applied_filters,
                metric_definitions=dict(compiled.metric_definitions),
                compiled_sql=compiled.lineage_sql
                if caller.can_view_compiled_sql
                else None,
            )
            response = ExecuteSemanticQueryResponse(
                query_id=query_id,
                trace_id=trace_id,
                dry_run=dsl_model.dry_run,
                columns=columns,
                rows=rows,
                row_count=row_count,
                is_truncated=is_truncated,
                truncation_reason=truncation_reason,
                execution_time_ms=exec_ms,
                lineage_summary=lineage_summary,
            )
        except Exception as exc:
            err = self._normalize_error(exc, trace_id=trace_id, datasource=datasource)
            _record_guardrail_block(err.error_code)
            await self._emit_audit(
                AuditEvent(
                    query_id=query_id,
                    trace_id=trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name="execute_semantic_query",
                    domain_name=domain_name,
                    datasource=datasource,
                    request_payload=sanitized_payload,
                    status=_audit_status_for_error(err.error),
                    error_code=err.error_code,
                    compile_ms=compile_ms,
                    exec_ms=exec_ms,
                )
            )
            raise err from exc

        await self._emit_audit(
            AuditEvent(
                query_id=query_id,
                trace_id=trace_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                tool_name="execute_semantic_query",
                domain_name=domain_name,
                datasource=datasource,
                request_payload=sanitized_payload,
                compiled_sql=compiled.sql,
                lineage_metadata={
                    "governance_status": "verified",
                    "dialect": dialect,
                    "physical_tables": _extract_physical_tables(
                        compiled.sql, ast=compiled.ast, dialect=dialect
                    ),
                    "metric_definitions": dict(compiled.metric_definitions),
                    "applied_filters": applied_filters,
                    "masked_columns": list(getattr(compiled, "masked_columns", ())),
                    "dry_run": dsl_model.dry_run,
                },
                status="success",
                compile_ms=compile_ms,
                exec_ms=exec_ms,
                row_count=response.row_count,
                is_truncated=response.is_truncated,
            )
        )
        return response

    async def explain_query_lineage(
        self,
        request: ExplainQueryLineageRequest,
        caller: CallerContext,
    ) -> ExplainQueryLineageResponse:
        """Return physical tables, formulas, applied filters, and redacted SQL for a past query_id."""
        payload = _sanitize_mapping(request.model_dump(mode="json"))
        if self._audit_query_store is None:
            err = AgentServiceError(
                AgentToolErrorPayload(
                    error_code="FEATURE_NOT_AVAILABLE",
                    http_status=501,
                    retryable_by_agent=False,
                    message="Query lineage store is not configured.",
                    details={"query_id": request.query_id},
                    suggested_fix="Use the lineage_summary returned by execute_semantic_query.",
                    trace_id=caller.trace_id,
                )
            )
            await self._emit_audit(
                AuditEvent(
                    query_id=request.query_id,
                    trace_id=caller.trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name="explain_query_lineage",
                    request_payload=payload,
                    status=_audit_status_for_error(err.error),
                    error_code=err.error_code,
                )
            )
            raise err

        entry = await self._audit_query_store.get_by_query_id(
            request.query_id,
            caller=caller,
            is_platform_admin=False,
            include_compiled_sql=caller.can_view_compiled_sql,
        )
        if entry is None:
            err = AgentServiceError(
                AgentToolErrorPayload(
                    error_code="QUERY_NOT_FOUND",
                    http_status=404,
                    retryable_by_agent=False,
                    message=f"No audit lineage record found for query_id '{request.query_id}'.",
                    details={"query_id": request.query_id},
                    suggested_fix="Verify the query_id belongs to your tenant and is within the audit retention window.",
                    trace_id=caller.trace_id,
                )
            )
            await self._emit_audit(
                AuditEvent(
                    query_id=request.query_id,
                    trace_id=caller.trace_id,
                    tenant_id=caller.tenant_id,
                    user_id=caller.user_id,
                    tool_name="explain_query_lineage",
                    request_payload=payload,
                    status="validation_error",
                    error_code=err.error_code,
                )
            )
            raise err

        stored_lineage = dict(getattr(entry, "lineage_json", None) or {})
        raw_sql = getattr(entry, "compiled_sql", None)
        dialect = stored_lineage.get("dialect")
        physical_tables = stored_lineage.get("physical_tables") or _extract_physical_tables(
            raw_sql, dialect=dialect if isinstance(dialect, str) else None
        )
        governance_status = stored_lineage.get(
            "governance_status",
            "unverified"
            if getattr(entry, "tool_name", None) == "execute_exploratory_query"
            else "verified",
        )
        created_at = getattr(entry, "created_at", None)
        lineage: dict[str, Any] = {
            "tool_name": getattr(entry, "tool_name", None),
            "domain": getattr(entry, "domain_name", None),
            "datasource": getattr(entry, "datasource_name", None),
            "status": getattr(entry, "status", None),
            "governance_status": governance_status,
            "physical_tables": list(physical_tables),
            "metric_definitions": dict(stored_lineage.get("metric_definitions") or {}),
            "applied_filters": list(stored_lineage.get("applied_filters") or []),
            "join_paths": list(stored_lineage.get("join_paths") or []),
            "mandatory_filter_policies": list(
                stored_lineage.get("mandatory_filter_policies") or []
            ),
            "caveats": list(stored_lineage.get("caveats") or []),
            "masked_columns": list(stored_lineage.get("masked_columns") or []),
            "request_dsl": getattr(entry, "request_dsl", None),
            "compiled_sql": raw_sql if caller.can_view_compiled_sql else None,
            "compile_ms": getattr(entry, "compile_ms", None),
            "exec_ms": getattr(entry, "exec_ms", None),
            "row_count": getattr(entry, "row_count", None),
            "is_truncated": getattr(entry, "is_truncated", None),
            "error_code": getattr(entry, "error_code", None),
            "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        }
        if stored_lineage.get("root_entity") is not None:
            lineage["root_entity"] = stored_lineage["root_entity"]

        return ExplainQueryLineageResponse(
            query_id=request.query_id,
            trace_id=getattr(entry, "trace_id", None) or caller.trace_id,
            status="ok",
            lineage=lineage,
        )


__all__ = [
    "AgentServiceError",
    "AgentToolService",
    "AuditEvent",
    "AuditSink",
    "AuditStatus",
    "NoopAuditSink",
]
