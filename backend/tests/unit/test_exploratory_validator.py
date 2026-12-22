from __future__ import annotations

from types import SimpleNamespace

import pytest

from semantic_layer.compiler.exploratory_validator import ExploratoryQueryValidator
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.domain.exploratory_dsl import ExploratoryQueryDSL
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _ir(**overrides: object):
    bundle = {
        "version": "1",
        "domain": "sales",
        "datasource": "analytics",
        "exploratory_queries": {
            "enabled": True,
            "allowed_roles": ["analyst"],
            "max_limit": 100,
            "max_filters": 5,
        },
        "entities": [
            {
                "name": "orders",
                "primary_key": "id",
                "exploratory": {
                    "enabled": True,
                    "mandatory_filters": [
                        {
                            "name": "production_only",
                            "field": "is_test",
                            "operator": "eq",
                            "value": False,
                        }
                    ],
                },
                "measures": [
                    {
                        "name": "amount",
                        "column": "amount",
                        "type": "decimal",
                        "allow_exploratory": True,
                    },
                    {
                        "name": "private_amount",
                        "column": "private_amount",
                        "type": "decimal",
                    },
                    {
                        "name": "ending_balance",
                        "column": "ending_balance",
                        "type": "decimal",
                        "allow_exploratory": True,
                        "non_additive": True,
                    },
                ],
                "dimensions": [
                    {"name": "id", "column": "id", "type": "integer"},
                    {"name": "region", "column": "region", "type": "string"},
                    {
                        "name": "is_test",
                        "column": "is_test",
                        "type": "boolean",
                        "hidden": True,
                    },
                    {
                        "name": "secret",
                        "column": "secret",
                        "type": "string",
                        "sensitivity": "pii",
                    },
                    {"name": "ordered_at", "column": "ordered_at", "type": "date"},
                ],
            }
        ],
    }
    bundle.update(overrides)
    return build_domain_ir(DomainBundle.model_validate(bundle))


def _caller(**overrides: object):
    values = {
        "can_execute_exploratory_query": True,
        "roles": ("analyst",),
        "allow_unbounded_partition_scan": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _query(**overrides: object) -> ExploratoryQueryDSL:
    values: dict[str, object] = {
        "domain": "sales",
        "root_entity": "orders",
        "purpose": {
            "user_question": "How much?",
            "reason": "No metric.",
            "considered_metrics": [],
        },
        "aggregations": [
            {"function": "sum", "field": "orders.amount", "alias": "total"}
        ],
        "limit": 100,
    }
    values.update(overrides)
    return ExploratoryQueryDSL.model_validate(values)


def _error_code(exc: pytest.ExceptionInfo[DSLValidationError]) -> str:
    return exc.value.error.error_code


def test_non_additive_measure_rejects_sum_but_allows_min_and_max() -> None:
    sum_query = _query(
        aggregations=[
            {"function": "sum", "field": "orders.ending_balance", "alias": "total"}
        ]
    )
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(sum_query, _ir(), _caller())
    assert _error_code(exc) == "EXPLORATORY_NUMERIC_FIELD_REQUIRED"

    for function in ("min", "max"):
        query = _query(
            aggregations=[
                {
                    "function": function,
                    "field": "orders.ending_balance",
                    "alias": "balance",
                }
            ]
        )
        ExploratoryQueryValidator.validate(query, _ir(), _caller())


@pytest.mark.parametrize(
    ("caller", "ir_change", "expected"),
    [
        (
            _caller(can_execute_exploratory_query=False),
            {},
            "EXPLORATORY_CAPABILITY_REQUIRED",
        ),
        (
            _caller(),
            {"exploratory_queries": {"enabled": False}},
            "EXPLORATORY_DISABLED",
        ),
        (_caller(roles=("viewer",)), {}, "EXPLORATORY_ROLE_FORBIDDEN"),
        (
            _caller(),
            {"entities": [{"name": "orders", "primary_key": "id"}]},
            "EXPLORATORY_ENTITY_DISABLED",
        ),
    ],
)
def test_authorization_gates(caller, ir_change, expected: str) -> None:
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(_query(), _ir(**ir_change), caller)
    assert _error_code(exc) == expected


@pytest.mark.parametrize(
    ("query_change", "expected"),
    [
        ({"limit": 101}, "EXPLORATORY_LIMIT_EXCEEDED"),
        (
            {
                "aggregations": [
                    {
                        "function": "sum",
                        "field": "orders.private_amount",
                        "alias": "total",
                    }
                ]
            },
            "EXPLORATORY_MEASURE_FORBIDDEN",
        ),
        (
            {
                "aggregations": [
                    {"function": "sum", "field": "orders.region", "alias": "total"}
                ]
            },
            "EXPLORATORY_NUMERIC_FIELD_REQUIRED",
        ),
        (
            {
                "aggregations": [
                    {"function": "sum", "field": "other.amount", "alias": "total"}
                ]
            },
            "EXPLORATORY_ROOT_FIELD_REQUIRED",
        ),
        ({"dimensions": ["orders.is_test"]}, "EXPLORATORY_FIELD_FORBIDDEN"),
        (
            {"filters": [{"field": "orders.secret", "operator": "eq", "value": "x"}]},
            "EXPLORATORY_FIELD_FORBIDDEN",
        ),
        (
            {"having": [{"field": "amount", "operator": "gt", "value": 1}]},
            "EXPLORATORY_HAVING_ALIAS_REQUIRED",
        ),
        (
            {"order_by": [{"field": "amount", "direction": "desc"}]},
            "EXPLORATORY_ORDER_OUTPUT_REQUIRED",
        ),
    ],
)
def test_exposure_and_reference_gates(query_change, expected: str) -> None:
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(_query(**query_change), _ir(), _caller())
    assert _error_code(exc) == expected


def test_normalizes_resolved_references_limits_and_partition_context() -> None:
    result = ExploratoryQueryValidator.validate(
        _query(
            dimensions=["orders.region"],
            time_dimension={
                "name": "orders.ordered_at",
                "granularity": "day",
                "date_range": ["2026-01-01", "2026-01-02"],
            },
            filters=[{"field": "orders.region", "operator": "eq", "value": "west"}],
            having=[{"field": "total", "operator": "gt", "value": 1}],
            order_by=[{"field": "total", "direction": "desc"}],
        ),
        _ir(),
        _caller(),
    )
    assert result.root_entity.name == "orders"
    assert result.aggregations[0].field.name == "amount"
    assert result.dimensions[0].dimension.name == "region"
    assert result.partition_context.max_range_days == 366
    assert result.partition_context.time_range == ("2026-01-01", "2026-01-02")
    assert result.mandatory_filter_names == ("production_only",)
    assert [flt.field for flt in result.where_filters] == [
        "orders.region",
        "orders.is_test",
    ]


def test_user_cannot_supply_hidden_mandatory_filter() -> None:
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(filters=[{"field": "orders.is_test", "operator": "eq", "value": False}]),
            _ir(),
            _caller(),
        )
    assert _error_code(exc) == "EXPLORATORY_FIELD_FORBIDDEN"


def test_mandatory_hidden_filter_remains_internal() -> None:
    result = ExploratoryQueryValidator.validate(_query(), _ir(), _caller())
    assert result.normalized_filters() == [
        {"field": "orders.is_test", "operator": "eq"}
    ]


@pytest.mark.parametrize(
    "filter_value",
    [
        {"field": "orders.is_test", "operator": "neq", "value": False},
        {"field": "orders.region", "operator": "in", "value": ["west"]},
    ],
)
def test_mandatory_conflicts_are_rejected(filter_value: dict[str, object]) -> None:
    ir = _ir()
    if filter_value["field"] == "orders.region":
        ir.entities["orders"].exploratory.mandatory_filters[0] = type(
            ir.entities["orders"].exploratory.mandatory_filters[0]
        )(name="only_east", field="region", operator="in", value=["east"])
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(filters=[filter_value]), ir, _caller()
        )
    expected = (
        "EXPLORATORY_FIELD_FORBIDDEN"
        if filter_value["field"] == "orders.is_test"
        else "MANDATORY_FILTER_CONFLICT"
    )
    assert _error_code(exc) == expected


def test_disjoint_mandatory_between_filters_are_rejected() -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(name="approved_id_range", field="id", operator="between", value=[10, 20])
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(
                filters=[
                    {"field": "orders.id", "operator": "between", "value": [30, 40]}
                ]
            ),
            ir,
            _caller(),
        )
    assert _error_code(exc) == "MANDATORY_FILTER_CONFLICT"


@pytest.mark.parametrize(
    ("mandatory", "query_filter"),
    [
        (("gt", 10), {"operator": "lte", "value": 10}),
        (("gte", 10), {"operator": "lt", "value": 10}),
        (("lt", 10), {"operator": "gte", "value": 10}),
        (("lte", 10), {"operator": "gt", "value": 10}),
        (("between", [10, 20]), {"operator": "gt", "value": 20}),
        (("between", [10, 20]), {"operator": "gte", "value": 21}),
        (("between", [10, 20]), {"operator": "lt", "value": 10}),
        (("between", [10, 20]), {"operator": "lte", "value": 9}),
        (("between", [10, 10]), {"operator": "gt", "value": 10}),
        (("gt", 10), {"operator": "between", "value": [10, 10]}),
        (("between", [10, 10]), {"operator": "lt", "value": 10}),
        (("lt", 10), {"operator": "between", "value": [10, 10]}),
    ],
)
def test_empty_ordered_mandatory_filter_intersections_are_rejected(
    mandatory: tuple[str, object], query_filter: dict[str, object]
) -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(name="id_range_policy", field="id", operator=mandatory[0], value=mandatory[1])
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(filters=[{"field": "orders.id", **query_filter}]),
            ir,
            _caller(),
        )
    assert _error_code(exc) == "MANDATORY_FILTER_CONFLICT"


@pytest.mark.parametrize(
    ("mandatory", "query_filter"),
    [
        (("gt", 10), {"operator": "lte", "value": 11}),
        (("gte", 10), {"operator": "lte", "value": 10}),
        (("between", [10, 20]), {"operator": "gt", "value": 19}),
        (("between", [10, 20]), {"operator": "lt", "value": 11}),
    ],
)
def test_non_empty_ordered_mandatory_filter_intersections_are_allowed(
    mandatory: tuple[str, object], query_filter: dict[str, object]
) -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(name="id_range_policy", field="id", operator=mandatory[0], value=mandatory[1])
    result = ExploratoryQueryValidator.validate(
        _query(filters=[{"field": "orders.id", **query_filter}]),
        ir,
        _caller(),
    )
    assert [filter_.operator for filter_ in result.where_filters] == [
        query_filter["operator"],
        mandatory[0],
    ]


def test_non_detectable_mandatory_conditions_combine_with_and() -> None:
    result = ExploratoryQueryValidator.validate(
        _query(
            filters=[{"field": "orders.region", "operator": "like", "value": "west%"}]
        ),
        _ir(),
        _caller(),
    )
    assert len(result.where_filters) == 2



@pytest.mark.parametrize(
    ("mandatory", "query_filter"),
    [
        (("eq", "east"), {"operator": "in", "value": ["west"]}),
        (("eq", "east"), {"operator": "between", "value": ["a", "d"]}),
        (("in", ["east"]), {"operator": "eq", "value": "west"}),
        (("in", ["east"]), {"operator": "between", "value": ["a", "d"]}),
        (("neq", "east"), {"operator": "eq", "value": "east"}),
        (("neq", "east"), {"operator": "in", "value": ["east"]}),
    ],
)
def test_mixed_mandatory_filter_conflicts_are_rejected(
    mandatory: tuple[str, object], query_filter: dict[str, object]
) -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(name="region_policy", field="region", operator=mandatory[0], value=mandatory[1])
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(filters=[{"field": "orders.region", **query_filter}]),
            ir,
            _caller(),
        )
    assert _error_code(exc) == "MANDATORY_FILTER_CONFLICT"


@pytest.mark.parametrize(
    "query_filter",
    [
        {"operator": "eq", "value": "east"},
        {"operator": "in", "value": ["east", "north"]},
    ],
)
def test_not_in_mandatory_filters_reject_only_excluded_requested_values(
    query_filter: dict[str, object],
) -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(
        name="excluded_regions",
        field="region",
        operator="not_in",
        value=["east", "north"],
    )
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(filters=[{"field": "orders.region", **query_filter}]),
            ir,
            _caller(),
        )
    assert _error_code(exc) == "MANDATORY_FILTER_CONFLICT"


def test_not_in_mandatory_filter_allows_requested_values_not_fully_excluded() -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(
        name="excluded_regions",
        field="region",
        operator="not_in",
        value=["east"],
    )
    result = ExploratoryQueryValidator.validate(
        _query(
            filters=[
                {"field": "orders.region", "operator": "in", "value": ["east", "west"]}
            ]
        ),
        ir,
        _caller(),
    )
    assert [filter_.operator for filter_ in result.where_filters] == ["in", "not_in"]


@pytest.mark.parametrize(
    "mandatory_operator, query_filter",
    [
        ("is_null", {"operator": "is_not_null"}),
        ("is_null", {"operator": "eq", "value": "east"}),
        ("is_null", {"operator": "neq", "value": "east"}),
        ("is_null", {"operator": "in", "value": ["east", "west"]}),
        ("is_null", {"operator": "not_in", "value": ["east"]}),
        ("is_null", {"operator": "gt", "value": "east"}),
        ("is_null", {"operator": "gte", "value": "east"}),
        ("is_null", {"operator": "lt", "value": "east"}),
        ("is_null", {"operator": "lte", "value": "east"}),
        ("is_null", {"operator": "between", "value": ["east", "west"]}),
        ("is_null", {"operator": "like", "value": "east%"}),
        ("is_not_null", {"operator": "is_null"}),
    ],
)
def test_null_mandatory_filters_reject_incompatible_requested_conditions(
    mandatory_operator: str, query_filter: dict[str, object]
) -> None:
    ir = _ir()
    ir.entities["orders"].exploratory.mandatory_filters[0] = type(
        ir.entities["orders"].exploratory.mandatory_filters[0]
    )(
        name="region_null_policy",
        field="region",
        operator=mandatory_operator,
    )
    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(filters=[{"field": "orders.region", **query_filter}]),
            ir,
            _caller(),
        )
    assert _error_code(exc) == "MANDATORY_FILTER_CONFLICT"


def test_order_by_allows_projected_dimension() -> None:
    result = ExploratoryQueryValidator.validate(
        _query(
            dimensions=["orders.region"],
            order_by=[{"field": "region", "direction": "asc"}],
        ),
        _ir(),
        _caller(),
    )
    assert result.order_by[0].field == "region"


def test_join_hints_are_validated_and_preserved() -> None:
    ir = _ir(
        entities=[
            {
                "name": "orders",
                "primary_key": "id",
                "exploratory": {"enabled": True},
                "measures": [
                    {
                        "name": "amount",
                        "column": "amount",
                        "type": "decimal",
                        "allow_exploratory": True,
                    }
                ],
                "dimensions": [{"name": "id", "column": "id", "type": "integer"}],
                "relationships": [
                    {
                        "name": "to_customer",
                        "target_entity": "customers",
                        "cardinality": "many_to_one",
                        "join_on": "orders.id = customers.order_id",
                    }
                ],
            },
            {
                "name": "customers",
                "primary_key": "order_id",
                "dimensions": [{"name": "order_id", "column": "order_id", "type": "integer"}],
            },
        ]
    )
    result = ExploratoryQueryValidator.validate(
        _query(join_hints={"customers": "orders.to_customer"}), ir, _caller()
    )
    assert result.join_hints == {"customers": "orders.to_customer"}

    with pytest.raises(DSLValidationError) as exc:
        ExploratoryQueryValidator.validate(
            _query(join_hints={"customers": "orders.missing"}), ir, _caller()
        )
    assert _error_code(exc) == "INVALID_JOIN_HINT"


def test_canonical_output_names_and_invalid_time_ranges_are_rejected() -> None:
    with pytest.raises(DSLValidationError) as collision:
        ExploratoryQueryValidator.validate(
            _query(
                dimensions=["orders.region"],
                aggregations=[
                    {"function": "sum", "field": "orders.amount", "alias": "region"}
                ],
            ),
            _ir(),
            _caller(),
        )
    assert _error_code(collision) == "EXPLORATORY_OUTPUT_NAME_COLLISION"

    with pytest.raises(DSLValidationError) as invalid_range:
        ExploratoryQueryValidator.validate(
            _query(
                time_dimension={
                    "name": "orders.ordered_at",
                    "date_range": ["2026-02-02", "2026-01-01"],
                }
            ),
            _ir(),
            _caller(),
        )
    assert _error_code(invalid_range) == "INVALID_DATE_RANGE"
