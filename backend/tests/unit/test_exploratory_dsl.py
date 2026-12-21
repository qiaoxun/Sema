from __future__ import annotations

import pytest
from pydantic import ValidationError

from semantic_layer.domain.exploratory_dsl import (
    ExploratoryAggregationDSL,
    ExploratoryPurposeDSL,
    ExploratoryQueryDSL,
)
from semantic_layer.retrieval.models import (
    ExecuteExploratoryQueryResponse,
    ExploratoryLineageSummaryModel,
    ExploratoryNormalizedQueryModel,
)


def _purpose() -> dict[str, object]:
    return {
        "user_question": "How many completed refunds were issued?",
        "reason": "No governed metric counts completed refunds.",
        "considered_metrics": [],
    }


def _aggregation(**overrides: object) -> dict[str, object]:
    aggregation: dict[str, object] = {
        "function": "count_rows",
        "alias": "refund_count",
    }
    aggregation.update(overrides)
    return aggregation


def _query(**overrides: object) -> dict[str, object]:
    query: dict[str, object] = {
        "domain": "sales",
        "root_entity": "sales_refund",
        "purpose": _purpose(),
        "aggregations": [_aggregation()],
    }
    query.update(overrides)
    return query


def test_exploratory_query_requires_strict_required_request_metadata() -> None:
    query = ExploratoryQueryDSL.model_validate(_query())

    assert query.limit == 500
    assert query.dry_run is False
    assert query.purpose.considered_metrics == []

    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(_query(unknown_key=True))
    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(
            _query(purpose={"user_question": "Question", "reason": "No metric fits."})
        )
    with pytest.raises(ValidationError):
        ExploratoryPurposeDSL.model_validate({**_purpose(), "extra": True})


@pytest.mark.parametrize(
    ("function", "field"),
    [
        ("count_non_null", "sales_refund.refund_id"),
        ("count_distinct", "sales_refund.refund_id"),
        ("sum", "sales_refund.refund_amount"),
        ("avg", "sales_refund.refund_amount"),
        ("min", "sales_refund.refund_amount"),
        ("max", "sales_refund.refund_amount"),
    ],
)
def test_non_row_count_aggregations_require_a_non_empty_field(function: str, field: str) -> None:
    aggregation = ExploratoryAggregationDSL(function=function, field=field, alias="result")

    assert aggregation.field == field

    with pytest.raises(ValidationError):
        ExploratoryAggregationDSL(function=function, alias="result")
    with pytest.raises(ValidationError):
        ExploratoryAggregationDSL(function=function, field="", alias="result")


def test_count_rows_forbids_a_field() -> None:
    aggregation = ExploratoryAggregationDSL(function="count_rows", alias="row_count")

    assert aggregation.field is None

    with pytest.raises(ValidationError):
        ExploratoryAggregationDSL(
            function="count_rows", field="sales_refund.refund_id", alias="row_count"
        )


@pytest.mark.parametrize("alias", ["total", "_total_2", "camelCase"])
def test_aggregation_aliases_are_conservative_identifiers(alias: str) -> None:
    assert ExploratoryAggregationDSL(function="count_rows", alias=alias).alias == alias


@pytest.mark.parametrize("alias", ["", "2total", "total-value", "total value", "total;drop"])
def test_aggregation_aliases_reject_unsafe_identifiers(alias: str) -> None:
    with pytest.raises(ValidationError):
        ExploratoryAggregationDSL(function="count_rows", alias=alias)


def test_query_rejects_duplicate_aggregation_aliases() -> None:
    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(
            _query(aggregations=[_aggregation(alias="refund_count"), _aggregation(alias="refund_count")])
        )


@pytest.mark.parametrize(
    ("dimensions", "time_dimension", "alias"),
    [
        (["region"], None, "region"),
        ([], {"name": "refund_date", "granularity": "day"}, "refund_date"),
    ],
)
def test_query_rejects_aggregation_aliases_colliding_with_projected_output_names(
    dimensions: list[str], time_dimension: dict[str, str] | None, alias: str
) -> None:
    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(
            _query(
                dimensions=dimensions,
                time_dimension=time_dimension,
                aggregations=[_aggregation(alias=alias)],
            )
        )


def test_time_dimension_without_granularity_does_not_reserve_an_output_name() -> None:
    query = ExploratoryQueryDSL.model_validate(
        _query(
            time_dimension={"name": "refund_date", "granularity": "none"},
            aggregations=[_aggregation(alias="refund_date")],
        )
    )

    assert query.aggregations[0].alias == "refund_date"


def test_having_permits_only_comparison_operators() -> None:
    query = ExploratoryQueryDSL.model_validate(
        _query(having=[{"field": "refund_count", "operator": "gte", "value": 100}])
    )

    assert query.having[0].operator == "gte"

    for operator in ("in", "not_in", "like", "is_null", "is_not_null"):
        with pytest.raises(ValidationError):
            ExploratoryQueryDSL.model_validate(
                _query(having=[{"field": "refund_count", "operator": operator, "value": 100}])
            )


def test_query_rejects_invalid_order_direction_and_enforces_bounds() -> None:
    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(
            _query(order_by=[{"field": "refund_count", "direction": "sideways"}])
        )

    assert ExploratoryQueryDSL.model_validate(_query(limit=1)).limit == 1
    assert ExploratoryQueryDSL.model_validate(_query(limit=5000)).limit == 5000
    for limit in (0, 5001):
        with pytest.raises(ValidationError):
            ExploratoryQueryDSL.model_validate(_query(limit=limit))

    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(_query(aggregations=[]))
    with pytest.raises(ValidationError):
        ExploratoryQueryDSL.model_validate(_query(dimensions=[f"dimension_{i}" for i in range(21)]))
    with pytest.raises(ValidationError):
        ExploratoryAggregationDSL.model_validate(
            _aggregation(filters=[{"field": f"status_{i}", "operator": "eq", "value": "ok"} for i in range(21)])
        )


def test_exploratory_response_exposes_unverified_governance_and_lineage() -> None:
    response = ExecuteExploratoryQueryResponse(
        query_id="qry_123",
        trace_id="tr_123",
        normalized_query=ExploratoryNormalizedQueryModel(
            root_entity="sales_refund",
            aggregations=[{"function": "count_rows", "alias": "refund_count"}],
            dimensions=["customer.region"],
        ),
        lineage_summary=ExploratoryLineageSummaryModel(
            datasource="analytics",
            root_entity="sales_refund",
            join_paths=["sales_refund.customer"],
            mandatory_filter_policies=["exclude_test_data"],
            caveats=["Refunds can be posted after the sale period."],
            compiled_sql="SELECT ...",
        ),
    )

    assert response.query_type == "exploratory"
    assert response.governance_status == "unverified"
    assert response.normalized_query.root_entity == "sales_refund"
    assert response.lineage_summary.join_paths == ["sales_refund.customer"]
    assert response.lineage_summary.mandatory_filter_policies == ["exclude_test_data"]
    assert response.lineage_summary.compiled_sql == "SELECT ..."
