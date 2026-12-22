from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from semantic_layer.domain.dsl_validator import (
    ResolvedDimensionRef,
    ValidatedDSL,
    ValidatedFilter,
)


@dataclass(frozen=True, slots=True)
class PartitionConstraintContext:
    """Metric-independent partition constraints resolved from a semantic query."""

    time_ref: ResolvedDimensionRef | None
    time_range: tuple[str, str] | None
    query_filters: Sequence[ValidatedFilter]
    max_range_days: int | None = None
    allow_unbounded_partition_scan: bool = False

    def __post_init__(self) -> None:
        if self.max_range_days is not None and self.max_range_days < 1:
            raise ValueError("max_range_days must be positive")

    @classmethod
    def from_validated_dsl(
        cls,
        validated_dsl: ValidatedDSL,
        *,
        caller_context: Any | None = None,
        max_range_days: int | None = None,
    ) -> PartitionConstraintContext:
        """Adapt the governed compiler's validated DSL at the guard boundary."""
        time_ref = validated_dsl.time_spec
        return cls(
            time_ref=time_ref,
            time_range=time_ref.date_range if time_ref is not None else None,
            query_filters=validated_dsl.where_filters,
            max_range_days=max_range_days,
            allow_unbounded_partition_scan=bool(
                getattr(caller_context, "allow_unbounded_partition_scan", False)
            ),
        )
