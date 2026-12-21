from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from semantic_layer.domain.dsl_schema import (
    FilterConditionDSL,
    OrderByDSL,
    TimeDimensionDSL,
)

AggregationFunction = Literal[
    "count_rows",
    "count_non_null",
    "count_distinct",
    "sum",
    "avg",
    "min",
    "max",
]
HavingOperator = Literal["eq", "neq", "gt", "gte", "lt", "lte", "between"]

_MAX_AGGREGATIONS = 20
_MAX_DIMENSIONS = 20
_MAX_FILTERS = 50
_MAX_AGGREGATION_FILTERS = 20
_MAX_HAVING = 20
_MAX_ORDER_BY = 20
_MAX_JOIN_HINTS = 20
_MAX_CONSIDERED_METRICS = 20
_ALIAS_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class _StrictModel(BaseModel):
    """Base model forbidding undeclared exploratory DSL properties."""

    model_config = ConfigDict(extra="forbid")


class ExploratoryPurposeDSL(_StrictModel):
    """Required explanation for using an unverified exploratory query."""

    user_question: str = Field(min_length=1, max_length=2_000)
    reason: str = Field(min_length=1, max_length=2_000)
    considered_metrics: list[str] = Field(max_length=_MAX_CONSIDERED_METRICS)


class ExploratoryAggregationDSL(_StrictModel):
    """One whitelisted aggregate over the selected root entity."""

    function: AggregationFunction
    field: str | None = Field(default=None, min_length=1)
    alias: str = Field(min_length=1, max_length=63)
    filters: list[FilterConditionDSL] = Field(default_factory=list, max_length=_MAX_AGGREGATION_FILTERS)

    @field_validator("alias")
    @classmethod
    def validate_alias(cls, alias: str) -> str:
        if not _ALIAS_PATTERN.fullmatch(alias):
            raise ValueError("alias must be a SQL-safe identifier")
        return alias

    @model_validator(mode="after")
    def validate_function_field(self) -> ExploratoryAggregationDSL:
        if self.function == "count_rows" and self.field is not None:
            raise ValueError("count_rows must not specify a field")
        if self.function != "count_rows" and self.field is None:
            raise ValueError(f"{self.function} requires a field")
        return self


class ExploratoryQueryDSL(_StrictModel):
    """Strict request contract for unverified exploratory aggregations."""

    domain: str = Field(min_length=1)
    root_entity: str = Field(min_length=1)
    purpose: ExploratoryPurposeDSL
    aggregations: list[ExploratoryAggregationDSL] = Field(min_length=1, max_length=_MAX_AGGREGATIONS)
    dimensions: list[str] = Field(default_factory=list, max_length=_MAX_DIMENSIONS)
    time_dimension: TimeDimensionDSL | None = None
    filters: list[FilterConditionDSL] = Field(default_factory=list, max_length=_MAX_FILTERS)
    having: list[FilterConditionDSL] = Field(default_factory=list, max_length=_MAX_HAVING)
    join_hints: dict[str, str] = Field(default_factory=dict, max_length=_MAX_JOIN_HINTS)
    order_by: list[OrderByDSL] = Field(default_factory=list, max_length=_MAX_ORDER_BY)
    limit: int = Field(default=500, ge=1, le=5000)
    dry_run: bool = False

    @field_validator("having")
    @classmethod
    def validate_having_operators(
        cls, having: list[FilterConditionDSL]
    ) -> list[FilterConditionDSL]:
        allowed_operators: set[HavingOperator] = {
            "eq",
            "neq",
            "gt",
            "gte",
            "lt",
            "lte",
            "between",
        }
        for condition in having:
            if condition.operator not in allowed_operators:
                raise ValueError("HAVING supports only comparison operators")
        return having

    @model_validator(mode="after")
    def validate_aggregation_aliases(self) -> ExploratoryQueryDSL:
        aliases = [aggregation.alias for aggregation in self.aggregations]
        if len(aliases) != len(set(aliases)):
            raise ValueError("aggregation aliases must be unique")

        projected_output_names = set(self.dimensions)
        if self.time_dimension is not None and self.time_dimension.granularity != "none":
            projected_output_names.add(self.time_dimension.name)
        if any(alias in projected_output_names for alias in aliases):
            raise ValueError("aggregation aliases must not collide with projected output names")
        return self
