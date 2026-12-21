from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlglot import exp

from semantic_layer.compiler.cte_builder import GrainSubPlan
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.compiler.partition_context import PartitionConstraintContext
from semantic_layer.compiler.time_compiler import (
    TimeInterval,
    build_unwrapped_range_predicates,
    derive_partition_interval,
    normalize_date_range,
)
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError
from semantic_layer.domain.dsl_validator import ValidatedFilter
from semantic_layer.domain.ir import DomainIR


class PartitionGuard:
    """Enforce bounded, sargable partition predicates for every active grain."""

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))

    def enforce(
        self,
        *,
        grain_plans: Sequence[GrainSubPlan],
        partition_context: PartitionConstraintContext,
        domain_ir: DomainIR,
        dialect: DialectName,
    ) -> Sequence[GrainSubPlan]:
        allow_unbounded = partition_context.allow_unbounded_partition_scan
        guarded: list[GrainSubPlan] = []
        for plan in grain_plans:
            entity = domain_ir.resolve_entity(plan.entity_key)
            partition = entity.physical_source.partition if entity and entity.physical_source else None
            if partition is None or not partition.require_filter:
                guarded.append(deepcopy(plan))
                continue

            interval = self._find_interval(plan, partition, partition_context, domain_ir)
            if interval is not None and partition.assume_no_future_partitions:
                interval = self._cap_future(interval, domain_ir)
            if interval is None or self._is_unbounded(interval):
                if not allow_unbounded:
                    self._raise(
                        "MISSING_PARTITION_FILTER",
                        f"Partition filter is required for grain '{plan.entity_key}'.",
                        details={
                            "partition_dimension": partition.dimension,
                            "max_range_days": partition.max_range_days,
                        },
                        suggested_fix=(
                            f"Add a bounded date range on '{partition.dimension}' "
                            "or a derivable event-time filter."
                        ),
                    )
                guarded.append(deepcopy(plan))
                continue

            if interval.end <= interval.start:
                self._raise(
                    "MISSING_PARTITION_FILTER",
                    f"Partition filter for '{plan.entity_key}' is empty.",
                    details={"partition_dimension": partition.dimension},
                    suggested_fix="Provide a non-empty half-open date range.",
                )
            requested_days = interval.span_days
            max_range_days = min(
                partition.max_range_days,
                partition_context.max_range_days
                if partition_context.max_range_days is not None
                else partition.max_range_days,
            )
            if requested_days > max_range_days and not allow_unbounded:
                self._raise(
                    "PARTITION_RANGE_EXCEEDED",
                    f"Partition range for '{plan.entity_key}' exceeds the configured maximum.",
                    details={
                        "partition_dimension": partition.dimension,
                        "requested_days": requested_days,
                        "max_range_days": max_range_days,
                    },
                    suggested_fix=(
                        f"Reduce the range to {partition.max_range_days} days or request "
                        "an authorized unbounded partition scan."
                    ),
                )

            col = exp.column(partition.column, table=plan.join_plan.root_alias)
            predicates = build_unwrapped_range_predicates(
                col,
                partition.physical_format,
                interval,
                tz_name=domain_ir.timezone,
                dialect=dialect,
            )
            guarded.append(
                replace(
                    deepcopy(plan),
                    where_predicates=[*deepcopy(plan.where_predicates), *predicates],
                    partition_predicates=predicates,
                )
            )
        return guarded

    def _find_interval(
        self,
        plan: GrainSubPlan,
        partition: Any,
        partition_context: PartitionConstraintContext,
        domain_ir: DomainIR,
    ) -> TimeInterval | None:
        if self._has_partition_or(plan, partition.column):
            self._raise(
                "MISSING_PARTITION_FILTER",
                "Partition predicates must remain top-level conjuncts for pruning.",
                details={"partition_dimension": partition.dimension},
                suggested_fix="Use a conjunctive bounded filter on the partition dimension.",
            )
        candidates: list[TimeInterval] = []
        time_spec = partition_context.time_ref
        time_range = partition_context.time_range
        if time_spec is not None and self._equi_joined(plan, time_spec, partition.column):
            if (
                time_spec.entity_key == plan.entity_key
                and time_spec.dimension.name == partition.dimension
                and time_range
            ):
                candidates.append(self._normalize(time_range, domain_ir))
            elif (
                time_spec.entity_key == plan.entity_key
                and partition.derived_from
                and time_spec.dimension.name == partition.derived_from.dimension
                and time_range
            ):
                candidates.append(self._derived(time_range, partition, domain_ir))
            elif (
                time_spec.entity_key != plan.entity_key
                and self._is_date_dimension(time_spec)
                and time_range
            ):
                candidates.append(self._normalize(time_range, domain_ir))

        for flt in partition_context.query_filters:
            ref = flt.dimension_ref
            if ref is None or not self._equi_joined(plan, ref, partition.column):
                continue
            if ref.entity_key == plan.entity_key and ref.dimension.name == partition.dimension:
                interval = self._filter_interval(flt, domain_ir)
                if interval is not None:
                    candidates.append(interval)
            elif (
                ref.entity_key == plan.entity_key
                and partition.derived_from
                and ref.dimension.name == partition.derived_from.dimension
            ):
                interval = self._filter_interval(flt, domain_ir)
                if interval is not None:
                    candidates.append(
                        self._buffer(
                            interval,
                            partition.derived_from.buffer_days_before,
                            partition.derived_from.buffer_days_after,
                        )
                    )
            elif ref.entity_key != plan.entity_key and self._is_date_dimension(ref):
                interval = self._filter_interval(flt, domain_ir)
                if interval is not None:
                    candidates.append(interval)

        if not candidates:
            return None
        start = max(item.start for item in candidates)
        end = min(item.end for item in candidates)
        if start >= end:
            return TimeInterval(start=start, end=end)
        return TimeInterval(start=start, end=end)

    @staticmethod
    def _has_partition_or(plan: GrainSubPlan, column: str) -> bool:
        return any(
            predicate.find(exp.Or) is not None
            and any(item.name == column for item in predicate.find_all(exp.Column))
            for predicate in plan.where_predicates
        )

    @staticmethod
    def _is_unbounded(interval: TimeInterval) -> bool:
        return interval.start.year <= 1 or interval.end.year >= 9999

    def _cap_future(self, interval: TimeInterval, domain_ir: DomainIR) -> TimeInterval:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(domain_ir.timezone)
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=tz)
        else:
            now = now.astimezone(tz)
        tomorrow = datetime.combine(
            now.date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=tz,
        )
        return TimeInterval(start=interval.start, end=min(interval.end, tomorrow))

    @staticmethod
    def _is_date_dimension(ref: Any) -> bool:
        return ref.dimension.type in {"date", "datetime", "timestamptz"}

    @staticmethod
    def _equi_joined(plan: GrainSubPlan, ref: Any, partition_column: str) -> bool:
        if ref.entity_key == plan.entity_key:
            # Direct filters need no join propagation. The validator has already
            # resolved the dimension to the grain's root entity.
            return True

        target_column = ref.dimension.column
        target_node = None
        if hasattr(ref, "raw"):
            try:
                target_node = plan.join_plan.node_for(ref)
            except KeyError:
                return False
        else:
            matching_nodes = [
                node for node in plan.join_plan.joins if node.entity_key == ref.entity_key
            ]
            if len(matching_nodes) != 1:
                return False
            target_node = matching_nodes[0]
        if target_node is None or target_node.join_on_ast is None:
            return False

        root_alias = plan.join_plan.root_alias
        target_alias = target_node.alias
        expected = {
            (root_alias, partition_column),
            (target_alias, target_column),
        }
        for equality in target_node.join_on_ast.find_all(exp.EQ):
            operands = (equality.this, equality.expression)
            if not all(isinstance(operand, exp.Column) for operand in operands):
                continue
            actual = {(operand.table, operand.name) for operand in operands}
            if actual == expected:
                return True
        return False

    @staticmethod
    def _normalize(bounds: tuple[str, str] | list[str], domain_ir: DomainIR) -> TimeInterval:
        return normalize_date_range(bounds[0], bounds[1], tz_name=domain_ir.timezone)

    def _derived(self, bounds: tuple[str, str] | list[str], partition: Any, domain_ir: DomainIR) -> TimeInterval:
        interval = self._normalize(bounds, domain_ir)
        rule = partition.derived_from
        return self._buffer(interval, rule.buffer_days_before, rule.buffer_days_after)

    @staticmethod
    def _buffer(interval: TimeInterval, before: int, after: int) -> TimeInterval:
        return derive_partition_interval(interval, before, after)

    def _filter_interval(self, flt: ValidatedFilter, domain_ir: DomainIR) -> TimeInterval | None:
        value = flt.value
        if flt.operator == "between":
            return self._normalize((str(value[0]), str(value[1])), domain_ir)
        if flt.operator == "eq":
            normalized = self._normalize((str(value), str(value)), domain_ir)
            if normalized.start == normalized.end:
                # ISO timestamps are represented to microsecond precision here;
                # use the smallest representable half-open interval, while the
                # date-only normalization above still spans the whole day.
                return TimeInterval(
                    start=normalized.start,
                    end=normalized.end + timedelta(microseconds=1),
                )
            return normalized
        if flt.operator in {"gte", "gt"}:
            normalized = self._normalize((str(value), str(value)), domain_ir)
            start = normalized.start if flt.operator == "gte" else normalized.end
            return TimeInterval(start=start, end=datetime.max.replace(tzinfo=start.tzinfo))
        if flt.operator in {"lte", "lt"}:
            normalized = self._normalize((str(value), str(value)), domain_ir)
            end = normalized.end if flt.operator == "lte" else normalized.start
            return TimeInterval(start=datetime.min.replace(tzinfo=end.tzinfo), end=end)
        return None

    @staticmethod
    def _raise(code: str, message: str, *, details: dict[str, Any], suggested_fix: str) -> None:
        raise DSLValidationError(
            SelfHealingError(
                error_code=code,
                http_status=422,
                retryable_by_agent=True,
                message=message,
                details=details,
                suggested_fix=suggested_fix,
            )
        )
