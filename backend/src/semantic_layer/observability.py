from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

import httpx
import structlog
from fastapi import Response
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
    SpanProcessor,
)
from opentelemetry.trace import Span, Status, StatusCode, Tracer
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.types import ASGIApp, Receive, Scope, Send

TOOL_CALLS_TOTAL = Counter(
    "sl_tool_calls_total",
    "Total semantic layer tool invocations",
    ["tool", "transport", "status", "error_code"],
)
COMPILE_DURATION_SECONDS = Histogram(
    "sl_compile_duration_seconds",
    "DSL-to-SQL compilation duration",
    ["domain", "dialect"],
)
RETRIEVAL_DURATION_SECONDS = Histogram(
    "sl_retrieval_duration_seconds",
    "Hybrid retrieval duration",
    ["domain"],
)
WAREHOUSE_EXEC_DURATION_SECONDS = Histogram(
    "sl_warehouse_exec_duration_seconds",
    "Warehouse query execution duration",
    ["datasource", "dialect"],
)
EXPLORATORY_QUERY_ATTEMPTS_TOTAL = Counter(
    "sl_exploratory_query_attempts_total",
    "Exploratory query attempts by stable execution outcome",
    ["query_type", "dialect", "outcome"],
)
GUARDRAIL_BLOCKS_TOTAL = Counter(
    "sl_guardrail_blocks_total",
    "Security and resource guardrail blocks",
    ["rule"],
)
POOL_IN_USE_CONNECTIONS = Gauge(
    "sl_pool_in_use_connections",
    "In-use warehouse pool connections",
    ["datasource"],
)
AUDIT_DROPPED_TOTAL = Counter(
    "sl_audit_dropped_total",
    "Total dropped audit events due to queue overflow or shutdown",
    ["reason"],
)
AGENT_RUNS_TOTAL = Counter(
    "sl_agent_runs_total",
    "Built-in agent runs by terminal outcome (rejected = failed pre-flight)",
    ["outcome"],
)
AGENT_LLM_TOKENS_TOTAL = Counter(
    "sl_agent_llm_tokens_total",
    "LLM tokens consumed by built-in agent runs",
    ["type"],
)
AGENT_RUN_DURATION_SECONDS = Histogram(
    "sl_agent_run_duration_seconds",
    "End-to-end built-in agent run duration",
)
AGENT_CONVERSATION_TURNS_TOTAL = Counter(
    "sl_agent_conversation_turns_total",
    "Conversation turns persisted by the built-in agent (saved, failed, or conversation missing)",
    ["outcome"],
)

_GUARDRAIL_ERROR_RULES: dict[str, str] = {
    "RLS_CONTEXT_MISSING": "rls",
    "RLS_CONTEXT_INVALID": "rls",
    "RLS_POLICY_MISCONFIGURED": "rls",
    "TENANT_FORBIDDEN": "rls",
    "AST_SECURITY_VIOLATION": "ast",
    "WAREHOUSE_READONLY_VIOLATION": "ast",
    "PARTITION_RANGE_EXCEEDED": "partition",
    "MISSING_PARTITION_FILTER": "partition",
    "QUERY_TIMEOUT": "timeout",
    "AGENT_ITERATION_LIMIT": "agent",
    "AGENT_TOOL_RETRY_LIMIT": "agent",
}

_SAFE_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_ACTIVE_TRACER_PROVIDER: TracerProvider | None = None
_logger = logging.getLogger(__name__)


def guardrail_rule_for_error_code(error_code: str) -> str | None:
    """Map a semantic layer error code to its guardrail metric rule label."""
    return _GUARDRAIL_ERROR_RULES.get(error_code)


def _otlp_any_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_otlp_any_value(item) for item in value]}}
    return {"stringValue": str(value)}


def _otlp_attributes(attrs: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not attrs:
        return []
    return [
        {"key": str(key), "value": _otlp_any_value(val)}
        for key, val in attrs.items()
        if val is not None
    ]


def _serialize_otlp_spans(spans: Sequence[ReadableSpan]) -> dict[str, Any]:
    grouped: dict[
        tuple[tuple[str, str], ...], tuple[dict[str, Any], list[dict[str, Any]]]
    ] = {}
    for span in spans:
        res_attrs = dict(span.resource.attributes) if span.resource is not None else {}
        res_key = tuple(sorted((str(k), str(v)) for k, v in res_attrs.items()))
        if res_key not in grouped:
            grouped[res_key] = (res_attrs, [])

        ctx = span.context
        parent_hex = f"{span.parent.span_id:016x}" if span.parent is not None else ""
        span_dict: dict[str, Any] = {
            "traceId": f"{ctx.trace_id:032x}",
            "spanId": f"{ctx.span_id:016x}",
            "name": span.name,
            "kind": span.kind.value,
            "startTimeUnixNano": str(span.start_time or 0),
            "endTimeUnixNano": str(span.end_time or 0),
            "attributes": _otlp_attributes(span.attributes),
            "status": {
                "code": span.status.status_code.value,
                **(
                    {"message": span.status.description}
                    if span.status.description
                    else {}
                ),
            },
        }
        if parent_hex:
            span_dict["parentSpanId"] = parent_hex
        grouped[res_key][1].append(span_dict)

    resource_spans = [
        {
            "resource": {"attributes": _otlp_attributes(res_attrs)},
            "scopeSpans": [{"scope": {"name": "semantic_layer"}, "spans": span_list}],
        }
        for res_attrs, span_list in grouped.values()
    ]
    return {"resourceSpans": resource_spans}


class OtlpHttpSpanExporter(SpanExporter):
    """Minimal OTLP/HTTP JSON SpanExporter backed by httpx.Client."""

    def __init__(
        self,
        endpoint: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 2.0,
    ) -> None:
        cleaned = endpoint.strip().rstrip("/")
        self._endpoint = (
            cleaned if cleaned.endswith("/v1/traces") else f"{cleaned}/v1/traces"
        )
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Export spans as OTLP/HTTP JSON, never raising on collector errors."""
        if not spans:
            return SpanExportResult.SUCCESS
        payload = _serialize_otlp_spans(spans)
        try:
            response = self._client.post(
                self._endpoint,
                json=payload,
                headers={"Content-Type": "application/json"},
            )
            if response.is_success:
                return SpanExportResult.SUCCESS
            _logger.warning(
                "otlp_export_http_error", extra={"status": response.status_code}
            )
            return SpanExportResult.FAILURE
        except Exception as exc:  # noqa: BLE001 — telemetry must never break requests
            _logger.warning(
                "otlp_export_failed", extra={"error_type": type(exc).__name__}
            )
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        """Close the underlying HTTP client if owned by this exporter."""
        if self._owns_client:
            self._client.close()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def init_tracing(
    service_name: str = "semantic-layer",
    otlp_endpoint: str | None = None,
    *,
    span_processor: SpanProcessor | None = None,
) -> TracerProvider:
    """Configure the in-process OpenTelemetry TracerProvider."""
    global _ACTIVE_TRACER_PROVIDER
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if span_processor is not None:
        provider.add_span_processor(span_processor)
    elif otlp_endpoint is not None and otlp_endpoint.strip():
        provider.add_span_processor(
            BatchSpanProcessor(OtlpHttpSpanExporter(otlp_endpoint.strip()))
        )

    _ACTIVE_TRACER_PROVIDER = provider
    if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        trace.set_tracer_provider(provider)
    return provider


def get_tracer(name: str = "semantic_layer") -> Tracer:
    """Return a Tracer from the active configured TracerProvider."""
    provider = _ACTIVE_TRACER_PROVIDER or trace.get_tracer_provider()
    return provider.get_tracer(name)


@contextmanager
def trace_span(
    name: str,
    *,
    trace_id: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> Iterator[Span]:
    """Create an OpenTelemetry span carrying sl.trace_id and recording errors cleanly."""
    span_attrs: dict[str, Any] = {}
    if attributes:
        for key, value in attributes.items():
            if value is not None:
                span_attrs[key] = value
    if trace_id:
        span_attrs["sl.trace_id"] = trace_id

    tracer = get_tracer()
    with tracer.start_as_current_span(name, attributes=span_attrs) as span:
        try:
            yield span
        except BaseException as exc:
            span.record_exception(exc)
            span.set_status(
                Status(
                    StatusCode.ERROR,
                    str(getattr(exc, "error_code", type(exc).__name__)),
                )
            )
            raise


class TraceIdMiddleware:
    """Ensure every HTTP response carries a valid X-Trace-Id header."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    @staticmethod
    def _fallback_trace_id(scope: Scope) -> str:
        raw_headers = {
            k.lower(): v.decode("latin-1") for k, v in scope.get("headers", [])
        }
        candidate = raw_headers.get(b"x-trace-id") or raw_headers.get(b"traceparent")
        if candidate is not None and _SAFE_TRACE_ID_RE.fullmatch(candidate):
            return candidate
        return f"tr_{uuid.uuid4().hex}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        state = scope.get("state")
        if not isinstance(state, dict):
            state = {}
            scope = {**scope, "state": state}
        fallback_trace_id = self._fallback_trace_id(scope)

        async def send_with_trace_id(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(key.lower() == b"x-trace-id" for key, _ in headers):
                    resolved = state.get("sl_trace_id")
                    trace_id = (
                        resolved
                        if isinstance(resolved, str) and resolved
                        else fallback_trace_id
                    )
                    headers.append((b"x-trace-id", trace_id.encode("utf-8")))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_trace_id)


def configure_logging(level: str = "INFO") -> None:
    """Configure structured JSON logging via structlog."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
    )


def metrics_response() -> Response:
    """Render Prometheus metrics in the standard exposition format."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


__all__ = [
    "AGENT_CONVERSATION_TURNS_TOTAL",
    "AGENT_LLM_TOKENS_TOTAL",
    "AGENT_RUNS_TOTAL",
    "AGENT_RUN_DURATION_SECONDS",
    "AUDIT_DROPPED_TOTAL",
    "COMPILE_DURATION_SECONDS",
    "EXPLORATORY_QUERY_ATTEMPTS_TOTAL",
    "GUARDRAIL_BLOCKS_TOTAL",
    "POOL_IN_USE_CONNECTIONS",
    "RETRIEVAL_DURATION_SECONDS",
    "TOOL_CALLS_TOTAL",
    "WAREHOUSE_EXEC_DURATION_SECONDS",
    "OtlpHttpSpanExporter",
    "TraceIdMiddleware",
    "configure_logging",
    "get_tracer",
    "guardrail_rule_for_error_code",
    "init_tracing",
    "metrics_response",
    "trace_span",
]
