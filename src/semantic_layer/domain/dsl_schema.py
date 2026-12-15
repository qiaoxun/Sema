from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TimeGranularity = Literal[
    "none",
    "raw",
    "hour",
    "day",
    "week",
    "month",
    "quarter",
    "year",
]
DimensionGranularity = Literal["hour", "day", "week", "month", "quarter", "year"]
FilterOperator = Literal[
    "eq",
    "neq",
    "in",
    "not_in",
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "like",
    "is_null",
    "is_not_null",
]
OrderDirection = Literal["asc", "desc"]
UnsharedDimensionMode = Literal["reject", "null_pad", "broadcast"]


class _StrictDSLModel(BaseModel):
    """Base model forbidding undeclared DSL properties."""

    model_config = ConfigDict(extra="forbid")


class TimeDimensionDSL(_StrictDSLModel):
    """Primary time dimension filter and optional series granularity."""

    name: str = Field(min_length=1)
    granularity: TimeGranularity = "none"
    date_range: list[str] | None = Field(default=None, min_length=2, max_length=2)


class FilterConditionDSL(_StrictDSLModel):
    """Flat predicate referencing a dimension or a requested metric."""

    field: str = Field(min_length=1)
    operator: FilterOperator
    value: Any = None
    scope_entity: str | None = None


class OrderByDSL(_StrictDSLModel):
    """Sort specification referencing a requested metric, dimension, or time column."""

    field: str = Field(min_length=1)
    direction: OrderDirection


class SemanticQueryDSL(_StrictDSLModel):
    """Agent-facing deterministic semantic query DSL."""

    domain: str | None = None
    metrics: list[str] = Field(min_length=1, max_length=20)
    dimensions: list[str] = Field(default_factory=list, max_length=20)
    time_dimension: TimeDimensionDSL | None = None
    filters: list[FilterConditionDSL] = Field(default_factory=list, max_length=50)
    join_hints: dict[str, str] = Field(default_factory=dict)
    unshared_dimension_mode: UnsharedDimensionMode = "reject"
    order_by: list[OrderByDSL] = Field(default_factory=list)
    limit: int = Field(default=500, ge=1, le=5000)
    dry_run: bool = False


class SelfHealingError(BaseModel):
    """Structured error payload enabling agent self-correction."""

    error_code: str
    http_status: int = 422
    retryable_by_agent: bool = True
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    suggested_fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize into a JSON-compatible dictionary."""
        return self.model_dump(mode="json")


class DSLValidationError(Exception):
    """Exception raised when SemanticQueryDSL fails semantic validation."""

    def __init__(self, error: SelfHealingError) -> None:
        self.error = error
        super().__init__(error.message)
