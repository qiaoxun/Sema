import json

import structlog

from semantic_layer.observability import (
    COMPILE_DURATION_SECONDS,
    RETRIEVAL_DURATION_SECONDS,
    TOOL_CALLS_TOTAL,
    configure_logging,
    metrics_response,
)


def test_configure_logging_outputs_json(capsys) -> None:
    configure_logging("INFO")
    logger = structlog.get_logger("test_observability")
    logger.info("hello_world", request_id="req-1")

    captured = capsys.readouterr()
    payload = json.loads(captured.out.strip().splitlines()[-1])
    assert payload["event"] == "hello_world"
    assert payload["request_id"] == "req-1"
    assert payload["level"] == "info"
    assert "timestamp" in payload


def test_configure_logging_filters_below_level(capsys) -> None:
    configure_logging("WARNING")
    logger = structlog.get_logger("test_observability_filter")
    logger.info("should_not_appear")
    logger.warning("should_appear")

    captured = capsys.readouterr()
    lines = [line for line in captured.out.strip().splitlines() if line]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["event"] == "should_appear"
    assert payload["level"] == "warning"


def test_prometheus_metrics_and_response() -> None:
    TOOL_CALLS_TOTAL.labels(
        tool="query_data", transport="http", status="ok", error_code=""
    ).inc()
    COMPILE_DURATION_SECONDS.labels(domain="sales", dialect="postgres").observe(0.012)
    RETRIEVAL_DURATION_SECONDS.labels(domain="sales").observe(0.005)

    response = metrics_response()
    assert response.status_code == 200
    body = response.body.decode("utf-8")
    assert "sl_tool_calls_total" in body
    assert "sl_compile_duration_seconds" in body
    assert "sl_retrieval_duration_seconds" in body
