from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlglot import exp

from semantic_layer.compiler.dialect import DialectName, sqlglot_dialect
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BUCKET_GRANULARITIES = frozenset({"hour", "day", "week", "month", "quarter", "year"})
_NATIVE_TEMPORAL_FORMATS = frozenset({"date", "datetime", "timestamp", "timestamptz"})
_SUPPORTED_PHYSICAL_FORMATS = _NATIVE_TEMPORAL_FORMATS | frozenset(
    {"int_yyyymmdd", "string_yyyy_mm_dd"}
)
_INT_CAST_TYPE_BY_DIALECT: dict[DialectName, str] = {
    "postgresql": "TEXT",
    "mysql": "CHAR",
    "doris": "VARCHAR",
}
_MYSQL_FORMAT_PATTERNS: dict[str, str] = {
    "hour": "%Y-%m-%d %H:00:00",
    "month": "%Y-%m-01",
    "year": "%Y-01-01",
}


@dataclass(frozen=True, slots=True)
class TimeInterval:
    """Canonical half-open ``[start, end)`` temporal interval."""

    start: datetime
    end: datetime

    @property
    def span_days(self) -> int:
        """Whole-day span between ``start`` and ``end``."""
        return (self.end - self.start).days


def _raise_date_range_error(message: str, *, details: dict[str, object] | None = None) -> None:
    raise DSLValidationError(
        SelfHealingError(
            error_code="INVALID_DATE_RANGE",
            http_status=422,
            retryable_by_agent=True,
            message=message,
            details=details or {},
            suggested_fix="Provide valid ISO-8601 dates or timestamps with start <= end.",
        )
    )


def _resolve_tz(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {tz_name!r}") from exc


def _parse_bound(raw: str, tz: ZoneInfo, *, is_end: bool) -> datetime:
    text = raw.strip()
    if _ISO_DATE_RE.match(text):
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError as exc:
            _raise_date_range_error(
                f"Invalid calendar date '{raw}'.",
                details={"value": raw},
            )
            raise AssertionError("unreachable") from exc
        if is_end:
            parsed_date += timedelta(days=1)
        return datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=tz)

    try:
        parsed_dt = datetime.fromisoformat(text)
    except ValueError as exc:
        _raise_date_range_error(
            f"Invalid ISO-8601 temporal bound '{raw}'.",
            details={"value": raw},
        )
        raise AssertionError("unreachable") from exc

    if parsed_dt.tzinfo is None:
        return parsed_dt.replace(tzinfo=tz)
    return parsed_dt.astimezone(tz)


def normalize_date_range(
    start_str: str,
    end_str: str,
    tz_name: str = "UTC",
) -> TimeInterval:
    """Lower inclusive calendar dates to half-open ``[start, next_day)`` or preserve ISO timestamps."""
    tz = _resolve_tz(tz_name)
    start = _parse_bound(start_str, tz, is_end=False)
    end = _parse_bound(end_str, tz, is_end=True)
    if start > end:
        _raise_date_range_error(
            f"Date range start '{start_str}' is after end '{end_str}'.",
            details={"start": start_str, "end": end_str},
        )
    return TimeInterval(start=start, end=end)


def derive_partition_interval(
    interval: TimeInterval,
    buffer_days_before: int = 0,
    buffer_days_after: int = 0,
) -> TimeInterval:
    """Expand a canonical ``TimeInterval`` by partition derivation buffer days."""
    if buffer_days_before < 0 or buffer_days_after < 0:
        raise ValueError("Partition buffer days must be >= 0.")
    return TimeInterval(
        start=interval.start - timedelta(days=buffer_days_before),
        end=interval.end + timedelta(days=buffer_days_after),
    )


def _format_datetime(dt: datetime) -> str:
    base = dt.strftime("%Y-%m-%d %H:%M:%S")
    if dt.microsecond:
        return f"{base}.{dt.microsecond:06d}"
    return base


def _inclusive_end_date(end_local: datetime) -> date:
    if end_local.time() == time(0, 0):
        return end_local.date() - timedelta(days=1)
    return end_local.date()


def _exclusive_end_date(end_local: datetime) -> date:
    if end_local.time() == time(0, 0):
        return end_local.date()
    return end_local.date() + timedelta(days=1)


def build_unwrapped_range_predicates(
    col_expr: exp.Expression,
    physical_format: str,
    interval: TimeInterval,
    tz_name: str = "UTC",
    dialect: DialectName = "postgresql",
) -> list[exp.Expression]:
    """Build sargable lower/upper predicates keeping ``col_expr`` unwrapped."""
    sqlglot_dialect(dialect)
    if physical_format not in _SUPPORTED_PHYSICAL_FORMATS:
        raise ValueError(f"Unsupported physical_format: {physical_format!r}")

    tz = _resolve_tz(tz_name)
    start_local = interval.start.astimezone(tz)
    end_local = interval.end.astimezone(tz)

    if physical_format == "date":
        lower = exp.Literal.string(start_local.date().isoformat())
        upper = exp.Literal.string(_exclusive_end_date(end_local).isoformat())
        return [
            exp.GTE(this=col_expr.copy(), expression=lower),
            exp.LT(this=col_expr.copy(), expression=upper),
        ]

    if physical_format in {"datetime", "timestamp"}:
        lower = exp.Literal.string(_format_datetime(start_local))
        upper = exp.Literal.string(_format_datetime(end_local))
        return [
            exp.GTE(this=col_expr.copy(), expression=lower),
            exp.LT(this=col_expr.copy(), expression=upper),
        ]

    if physical_format == "timestamptz":
        start_utc = interval.start.astimezone(UTC)
        end_utc = interval.end.astimezone(UTC)
        suffix = "+00" if dialect == "postgresql" else ""
        lower = exp.Literal.string(f"{_format_datetime(start_utc)}{suffix}")
        upper = exp.Literal.string(f"{_format_datetime(end_utc)}{suffix}")
        return [
            exp.GTE(this=col_expr.copy(), expression=lower),
            exp.LT(this=col_expr.copy(), expression=upper),
        ]

    end_inclusive = _inclusive_end_date(end_local)
    if physical_format == "int_yyyymmdd":
        lower_num = int(start_local.date().strftime("%Y%m%d"))
        upper_num = int(end_inclusive.strftime("%Y%m%d"))
        return [
            exp.GTE(this=col_expr.copy(), expression=exp.Literal.number(lower_num)),
            exp.LTE(this=col_expr.copy(), expression=exp.Literal.number(upper_num)),
        ]

    # string_yyyy_mm_dd
    return [
        exp.GTE(this=col_expr.copy(), expression=exp.Literal.string(start_local.date().isoformat())),
        exp.LTE(this=col_expr.copy(), expression=exp.Literal.string(end_inclusive.isoformat())),
    ]


def _normalize_column_to_date(
    col_expr: exp.Expression,
    physical_format: str,
    dialect: DialectName,
) -> exp.Expression:
    sg_dialect = sqlglot_dialect(dialect)
    if physical_format in _NATIVE_TEMPORAL_FORMATS:
        return col_expr.copy()

    if physical_format == "int_yyyymmdd":
        cast_type = exp.DataType.build(_INT_CAST_TYPE_BY_DIALECT[dialect], dialect=sg_dialect)
        return exp.StrToDate(
            this=exp.cast(col_expr.copy(), cast_type),
            format=exp.Literal.string("%Y%m%d"),
        )

    if physical_format == "string_yyyy_mm_dd":
        if dialect == "doris":
            return exp.cast(col_expr.copy(), exp.DataType.build("DATE", dialect=sg_dialect))
        return exp.StrToDate(
            this=col_expr.copy(),
            format=exp.Literal.string("%Y-%m-%d"),
        )

    raise ValueError(f"Unsupported physical_format: {physical_format!r}")


def _build_mysql_bucket_expr(norm_col: exp.Expression, granularity: str) -> exp.Expression:
    if granularity in _MYSQL_FORMAT_PATTERNS:
        return exp.TimeToStr(
            this=norm_col,
            format=exp.Literal.string(_MYSQL_FORMAT_PATTERNS[granularity]),
        )
    if granularity == "day":
        return exp.TsOrDsToDate(this=norm_col)
    if granularity == "week":
        return exp.TsOrDsToDate(
            this=exp.DateSub(
                this=norm_col.copy(),
                expression=exp.Anonymous(this="WEEKDAY", expressions=[norm_col.copy()]),
                unit=exp.Var(this="DAY"),
            )
        )
    # quarter
    return exp.Add(
        this=exp.Anonymous(
            this="MAKEDATE",
            expressions=[exp.Year(this=norm_col.copy()), exp.Literal.number(1)],
        ),
        expression=exp.Interval(
            this=exp.Paren(
                this=exp.Mul(
                    this=exp.Paren(
                        this=exp.Sub(
                            this=exp.Quarter(this=norm_col.copy()),
                            expression=exp.Literal.number(1),
                        )
                    ),
                    expression=exp.Literal.number(3),
                )
            ),
            unit=exp.Var(this="MONTH"),
        ),
    )


def build_time_bucket_expr(
    col_expr: exp.Expression,
    granularity: str,
    physical_format: str = "date",
    dialect: DialectName = "postgresql",
) -> exp.Expression:
    """Build a multi-dialect SQLGlot time-bucketing expression for SELECT/GROUP BY."""
    sg_dialect = sqlglot_dialect(dialect)
    if physical_format not in _SUPPORTED_PHYSICAL_FORMATS:
        raise ValueError(f"Unsupported physical_format: {physical_format!r}")

    if granularity == "raw":
        return col_expr

    if granularity not in _BUCKET_GRANULARITIES:
        raise ValueError(f"Unsupported time bucket granularity: {granularity!r}")

    norm_col = _normalize_column_to_date(col_expr, physical_format, dialect)
    if dialect == "mysql":
        return _build_mysql_bucket_expr(norm_col, granularity)

    trunc = exp.TimestampTrunc(this=norm_col, unit=exp.Var(this=granularity.upper()))
    if dialect == "postgresql" and granularity != "hour":
        return exp.cast(trunc, exp.DataType.build("DATE", dialect=sg_dialect))
    return trunc
