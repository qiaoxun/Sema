import logging

import structlog
from fastapi import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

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
AUDIT_DROPPED_TOTAL = Counter(
    "sl_audit_dropped_total",
    "Total dropped audit events due to queue overflow or shutdown",
    ["reason"],
)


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
