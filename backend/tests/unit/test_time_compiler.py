from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import sqlglot
from sqlglot import exp

from semantic_layer.compiler.dialect import DialectName, sqlglot_dialect
from semantic_layer.compiler.time_compiler import (
    TimeInterval,
    build_time_bucket_expr,
    build_unwrapped_range_predicates,
    derive_partition_interval,
    normalize_date_range,
)
from semantic_layer.domain.dsl_schema import DSLValidationError

ALL_DIALECTS: tuple[DialectName, ...] = ("postgresql", "mysql", "doris")


def test_normalize_date_range_calendar_dates_half_open() -> None:
    interval = normalize_date_range("2026-01-01", "2026-11-30", "Asia/Shanghai")
    sh = ZoneInfo("Asia/Shanghai")

    assert isinstance(interval, TimeInterval)
    assert interval.start == datetime(2026, 1, 1, 0, 0, 0, tzinfo=sh)
    assert interval.end == datetime(2026, 12, 1, 0, 0, 0, tzinfo=sh)


def test_normalize_date_range_single_day() -> None:
    interval = normalize_date_range("2026-02-28", "2026-02-28", "UTC")
    utc = ZoneInfo("UTC")

    assert interval.start == datetime(2026, 2, 28, 0, 0, 0, tzinfo=utc)
    assert interval.end == datetime(2026, 3, 1, 0, 0, 0, tzinfo=utc)


def test_normalize_date_range_iso_timestamps_preserve_exact_precision() -> None:
    interval = normalize_date_range(
        "2026-01-01T08:00:00",
        "2026-01-01T12:00:00",
        "Asia/Shanghai",
    )
    sh = ZoneInfo("Asia/Shanghai")

    assert interval.start == datetime(2026, 1, 1, 8, 0, 0, tzinfo=sh)
    assert interval.end == datetime(2026, 1, 1, 12, 0, 0, tzinfo=sh)


def test_normalize_date_range_iso_timestamps_with_microseconds_and_offset() -> None:
    interval = normalize_date_range(
        "2026-01-01T08:00:00.250000Z",
        "2026-01-01T12:30:45.500000+00:00",
        "Asia/Shanghai",
    )
    sh = ZoneInfo("Asia/Shanghai")

    assert interval.start == datetime(2026, 1, 1, 16, 0, 0, 250000, tzinfo=sh)
    assert interval.end == datetime(2026, 1, 1, 20, 30, 45, 500000, tzinfo=sh)


def test_normalize_date_range_rejects_inverted_bounds() -> None:
    with pytest.raises(DSLValidationError) as exc_info:
        normalize_date_range("2026-12-01", "2026-01-01", "Asia/Shanghai")
    assert exc_info.value.error.error_code == "INVALID_DATE_RANGE"


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_build_unwrapped_range_predicates_date_and_datetime(dialect: DialectName) -> None:
    col = exp.column("order_dt", table="t_sales_order")
    sg_dialect = sqlglot_dialect(dialect)
    interval = normalize_date_range("2026-01-01", "2026-11-30", "Asia/Shanghai")

    date_preds = build_unwrapped_range_predicates(
        col, "date", interval, "Asia/Shanghai", dialect
    )
    assert len(date_preds) == 2
    assert isinstance(date_preds[0], exp.GTE)
    assert isinstance(date_preds[1], exp.LT)
    assert date_preds[0].this == col
    assert date_preds[1].this == col
    date_sql = exp.and_(*date_preds).sql(dialect=sg_dialect, identify=True)
    assert ">= '2026-01-01'" in date_sql
    assert "< '2026-12-01'" in date_sql

    dt_preds = build_unwrapped_range_predicates(
        col, "datetime", interval, "Asia/Shanghai", dialect
    )
    assert len(dt_preds) == 2
    assert isinstance(dt_preds[0], exp.GTE)
    assert isinstance(dt_preds[1], exp.LT)
    assert dt_preds[0].this == col
    assert dt_preds[1].this == col
    dt_sql = exp.and_(*dt_preds).sql(dialect=sg_dialect, identify=True)
    assert ">= '2026-01-01 00:00:00'" in dt_sql
    assert "< '2026-12-01 00:00:00'" in dt_sql


def test_build_unwrapped_range_predicates_datetime_preserves_timestamp_precision() -> None:
    col = exp.column("created_at", table="t_sales_order")
    interval = normalize_date_range(
        "2026-01-01T08:00:00",
        "2026-01-01T12:00:00",
        "Asia/Shanghai",
    )
    preds = build_unwrapped_range_predicates(
        col, "datetime", interval, "Asia/Shanghai", "postgresql"
    )
    sql = exp.and_(*preds).sql(dialect="postgres", identify=True)
    assert sql == (
        '"t_sales_order"."created_at" >= \'2026-01-01 08:00:00\' '
        'AND "t_sales_order"."created_at" < \'2026-01-01 12:00:00\''
    )


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_build_unwrapped_range_predicates_timestamptz_converts_to_utc(
    dialect: DialectName,
) -> None:
    col = exp.column("created_at", table="t_sales_order")
    sg_dialect = sqlglot_dialect(dialect)
    interval = normalize_date_range("2026-01-01", "2026-11-30", "Asia/Shanghai")

    preds = build_unwrapped_range_predicates(
        col, "timestamptz", interval, "Asia/Shanghai", dialect
    )
    assert len(preds) == 2
    assert isinstance(preds[0], exp.GTE)
    assert isinstance(preds[1], exp.LT)
    assert preds[0].this == col
    assert preds[1].this == col

    sql = exp.and_(*preds).sql(dialect=sg_dialect, identify=True)
    if dialect == "postgresql":
        assert ">= '2025-12-31 16:00:00+00'" in sql
        assert "< '2026-11-30 16:00:00+00'" in sql
    else:
        assert ">= '2025-12-31 16:00:00'" in sql
        assert "< '2026-11-30 16:00:00'" in sql


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_build_unwrapped_range_predicates_int_and_string_formats(
    dialect: DialectName,
) -> None:
    col = exp.column("dt", table="t_sales_order")
    sg_dialect = sqlglot_dialect(dialect)
    interval = normalize_date_range("2026-01-01", "2026-11-30", "Asia/Shanghai")

    int_preds = build_unwrapped_range_predicates(
        col, "int_yyyymmdd", interval, "Asia/Shanghai", dialect
    )
    assert len(int_preds) == 2
    assert isinstance(int_preds[0], exp.GTE)
    assert isinstance(int_preds[1], exp.LTE)
    assert int_preds[0].this == col
    assert int_preds[1].this == col
    int_sql = exp.and_(*int_preds).sql(dialect=sg_dialect, identify=True)
    assert ">= 20260101" in int_sql
    assert "<= 20261130" in int_sql

    str_preds = build_unwrapped_range_predicates(
        col, "string_yyyy_mm_dd", interval, "Asia/Shanghai", dialect
    )
    assert len(str_preds) == 2
    assert isinstance(str_preds[0], exp.GTE)
    assert isinstance(str_preds[1], exp.LTE)
    assert str_preds[0].this == col
    assert str_preds[1].this == col
    str_sql = exp.and_(*str_preds).sql(dialect=sg_dialect, identify=True)
    assert ">= '2026-01-01'" in str_sql
    assert "<= '2026-11-30'" in str_sql


def test_derive_partition_interval_applies_buffers_cleanly() -> None:
    base = normalize_date_range("2026-01-01", "2026-11-30", "Asia/Shanghai")
    derived = derive_partition_interval(base, buffer_days_before=1, buffer_days_after=1)

    assert derived.start == base.start - timedelta(days=1)
    assert derived.end == base.end + timedelta(days=1)

    col = exp.column("dt", table="t_sales_order")
    date_preds = build_unwrapped_range_predicates(
        col, "date", derived, "Asia/Shanghai", "postgresql"
    )
    assert exp.and_(*date_preds).sql(dialect="postgres", identify=True) == (
        '"t_sales_order"."dt" >= \'2025-12-31\' '
        'AND "t_sales_order"."dt" < \'2026-12-02\''
    )

    int_preds = build_unwrapped_range_predicates(
        col, "int_yyyymmdd", derived, "Asia/Shanghai", "doris"
    )
    assert exp.and_(*int_preds).sql(dialect="doris", identify=True) == (
        "`t_sales_order`.`dt` >= 20251231 "
        "AND `t_sales_order`.`dt` <= 20261201"
    )


def test_derive_partition_interval_rejects_negative_buffers() -> None:
    base = normalize_date_range("2026-01-01", "2026-01-31", "UTC")
    with pytest.raises(ValueError, match="buffer"):
        derive_partition_interval(base, buffer_days_before=-1, buffer_days_after=0)
    with pytest.raises(ValueError, match="buffer"):
        derive_partition_interval(base, buffer_days_before=0, buffer_days_after=-1)


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_build_time_bucket_expr_raw_returns_col_expr(dialect: DialectName) -> None:
    col = exp.column("order_date", table="t_sales_order")
    result = build_time_bucket_expr(col, "raw", "date", dialect)
    assert result == col


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
@pytest.mark.parametrize(
    "granularity",
    ["hour", "day", "week", "month", "quarter", "year"],
)
def test_build_time_bucket_expr_native_formats_across_dialects(
    dialect: DialectName,
    granularity: str,
) -> None:
    col = exp.column("order_dt", table="t_sales_order")
    expr = build_time_bucket_expr(col, granularity, "datetime", dialect)
    sg_dialect = sqlglot_dialect(dialect)
    sql = expr.sql(dialect=sg_dialect, identify=True)

    # Round-trip parse verification in target dialect
    parsed = sqlglot.parse_one(sql, read=sg_dialect)
    assert isinstance(parsed, exp.Expression)

    if dialect == "postgresql":
        expected = {
            "hour": 'DATE_TRUNC(\'HOUR\', "t_sales_order"."order_dt")',
            "day": 'CAST(DATE_TRUNC(\'DAY\', "t_sales_order"."order_dt") AS DATE)',
            "week": 'CAST(DATE_TRUNC(\'WEEK\', "t_sales_order"."order_dt") AS DATE)',
            "month": 'CAST(DATE_TRUNC(\'MONTH\', "t_sales_order"."order_dt") AS DATE)',
            "quarter": 'CAST(DATE_TRUNC(\'QUARTER\', "t_sales_order"."order_dt") AS DATE)',
            "year": 'CAST(DATE_TRUNC(\'YEAR\', "t_sales_order"."order_dt") AS DATE)',
        }[granularity]
        assert sql == expected
    elif dialect == "doris":
        expected = {
            "hour": "DATE_TRUNC(`t_sales_order`.`order_dt`, 'HOUR')",
            "day": "DATE_TRUNC(`t_sales_order`.`order_dt`, 'DAY')",
            "week": "DATE_TRUNC(`t_sales_order`.`order_dt`, 'WEEK')",
            "month": "DATE_TRUNC(`t_sales_order`.`order_dt`, 'MONTH')",
            "quarter": "DATE_TRUNC(`t_sales_order`.`order_dt`, 'QUARTER')",
            "year": "DATE_TRUNC(`t_sales_order`.`order_dt`, 'YEAR')",
        }[granularity]
        assert sql == expected
    else:
        expected = {
            "hour": "DATE_FORMAT(`t_sales_order`.`order_dt`, '%Y-%m-%d %H:00:00')",
            "day": "DATE(`t_sales_order`.`order_dt`)",
            "week": (
                "DATE(DATE_SUB(`t_sales_order`.`order_dt`, "
                "INTERVAL (WEEKDAY(`t_sales_order`.`order_dt`)) DAY))"
            ),
            "month": "DATE_FORMAT(`t_sales_order`.`order_dt`, '%Y-%m-01')",
            "quarter": (
                "MAKEDATE(YEAR(`t_sales_order`.`order_dt`), 1) + "
                "INTERVAL ((QUARTER(`t_sales_order`.`order_dt`) - 1) * 3) MONTH"
            ),
            "year": "DATE_FORMAT(`t_sales_order`.`order_dt`, '%Y-01-01')",
        }[granularity]
        assert sql == expected


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_build_time_bucket_expr_int_yyyymmdd_normalization(dialect: DialectName) -> None:
    col = exp.column("dt_key", table="t_sales_order")
    sg_dialect = sqlglot_dialect(dialect)

    expr = build_time_bucket_expr(col, "month", "int_yyyymmdd", dialect)
    sql = expr.sql(dialect=sg_dialect, identify=True)
    sqlglot.parse_one(sql, read=sg_dialect)

    if dialect == "postgresql":
        assert sql == (
            'CAST(DATE_TRUNC(\'MONTH\', TO_DATE(CAST("t_sales_order"."dt_key" AS TEXT), '
            "'YYYYMMDD')) AS DATE)"
        )
    elif dialect == "mysql":
        assert sql == (
            "DATE_FORMAT(STR_TO_DATE(CAST(`t_sales_order`.`dt_key` AS CHAR), '%Y%m%d'), "
            "'%Y-%m-01')"
        )
    else:
        assert sql == (
            "DATE_TRUNC(STR_TO_DATE(CAST(`t_sales_order`.`dt_key` AS VARCHAR), '%Y%m%d'), "
            "'MONTH')"
        )


@pytest.mark.parametrize("dialect", ALL_DIALECTS)
def test_build_time_bucket_expr_string_yyyy_mm_dd_normalization(
    dialect: DialectName,
) -> None:
    col = exp.column("dt_str", table="t_sales_order")
    sg_dialect = sqlglot_dialect(dialect)

    expr = build_time_bucket_expr(col, "week", "string_yyyy_mm_dd", dialect)
    sql = expr.sql(dialect=sg_dialect, identify=True)
    sqlglot.parse_one(sql, read=sg_dialect)

    if dialect == "postgresql":
        assert sql == (
            'CAST(DATE_TRUNC(\'WEEK\', TO_DATE("t_sales_order"."dt_str", '
            "'YYYY-MM-DD')) AS DATE)"
        )
    elif dialect == "mysql":
        assert sql == (
            "DATE(DATE_SUB(STR_TO_DATE(`t_sales_order`.`dt_str`, '%Y-%m-%d'), "
            "INTERVAL (WEEKDAY(STR_TO_DATE(`t_sales_order`.`dt_str`, '%Y-%m-%d'))) DAY))"
        )
    else:
        assert sql == "DATE_TRUNC(CAST(`t_sales_order`.`dt_str` AS DATE), 'WEEK')"


def test_build_time_bucket_expr_rejects_invalid_granularity_or_format() -> None:
    col = exp.column("dt", table="t_sales_order")
    with pytest.raises(ValueError, match="granularity"):
        build_time_bucket_expr(col, "none", "date", "postgresql")
    with pytest.raises(ValueError, match="physical_format"):
        build_time_bucket_expr(col, "day", "epoch_ms", "postgresql")
