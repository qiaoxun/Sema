from __future__ import annotations

from types import SimpleNamespace

import pytest

from semantic_layer.compiler.partition_context import PartitionConstraintContext


def test_partition_constraint_context_adapts_validated_query_and_capability() -> None:
    time_ref = SimpleNamespace(date_range=("2026-01-01", "2026-01-03"))
    query_filters = [SimpleNamespace(field="orders.dt")]
    validated_dsl = SimpleNamespace(time_spec=time_ref, where_filters=query_filters)
    caller_context = SimpleNamespace(allow_unbounded_partition_scan=True)

    context = PartitionConstraintContext.from_validated_dsl(
        validated_dsl,
        caller_context=caller_context,
        max_range_days=30,
    )

    assert context.time_ref is time_ref
    assert context.time_range == ("2026-01-01", "2026-01-03")
    assert context.query_filters is query_filters
    assert context.max_range_days == 30
    assert context.allow_unbounded_partition_scan is True


def test_partition_constraint_context_defaults_to_no_extra_cap_or_unbounded_access() -> None:
    validated_dsl = SimpleNamespace(time_spec=None, where_filters=[])

    context = PartitionConstraintContext.from_validated_dsl(validated_dsl)

    assert context.time_ref is None
    assert context.time_range is None
    assert context.query_filters == []
    assert context.max_range_days is None
    assert context.allow_unbounded_partition_scan is False


def test_partition_constraint_context_rejects_non_positive_range_cap() -> None:
    validated_dsl = SimpleNamespace(time_spec=None, where_filters=[])

    with pytest.raises(ValueError, match="max_range_days must be positive"):
        PartitionConstraintContext.from_validated_dsl(validated_dsl, max_range_days=0)
