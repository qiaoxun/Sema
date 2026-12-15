from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from semantic_layer.domain.dsl_schema import (
    DSLValidationError,
    FilterConditionDSL,
    OrderByDSL,
    SelfHealingError,
    SemanticQueryDSL,
    TimeDimensionDSL,
)
from semantic_layer.domain.dsl_validator import (
    DSLValidator,
    ValidatedDSL,
    _parse_temporal_literal,
)
from semantic_layer.domain.ir import DomainIR, build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _build_test_domain_ir() -> DomainIR:
    crm_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "core_crm",
            "datasource": "prod_doris",
            "timezone": "Asia/Shanghai",
            "entities": [
                {
                    "name": "region",
                    "primary_key": "region_id",
                    "dimensions": [
                        {"name": "region_name", "column": "region_name", "type": "string"}
                    ],
                },
                {
                    "name": "customer",
                    "primary_key": "customer_id",
                    "dimensions": [
                        {"name": "industry", "column": "industry", "type": "string"}
                    ],
                    "relationships": [
                        {
                            "name": "to_region",
                            "target_entity": "region",
                            "cardinality": "many_to_one",
                            "join_on": "customer.region_id = region.region_id",
                        }
                    ],
                },
            ],
            "metrics": [
                {
                    "name": "active_customers",
                    "type": "atomic",
                    "entity": "customer",
                    "expression": "COUNT(DISTINCT customer.customer_id)",
                }
            ],
        }
    )
    crm_ir = build_domain_ir(crm_bundle)

    sales_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales_analytics",
            "datasource": "prod_doris",
            "timezone": "Asia/Shanghai",
            "imports": [{"domain": "core_crm", "alias": "crm"}],
            "entities": [
                {
                    "name": "address",
                    "primary_key": "address_id",
                    "dimensions": [
                        {"name": "city", "column": "city", "type": "string"},
                        {"name": "province", "column": "province", "type": "string"},
                    ],
                },
                {
                    "name": "order_item",
                    "primary_key": "item_id",
                    "dimensions": [
                        {"name": "sku", "column": "sku", "type": "string"},
                    ],
                },
                {
                    "name": "sales_order",
                    "primary_key": "order_id",
                    "default_time_dimension": "order_date",
                    "measures": [
                        {"name": "total_amount", "column": "total_amount", "type": "decimal"}
                    ],
                    "dimensions": [
                        {"name": "order_date", "column": "dt", "type": "date"},
                        {"name": "created_at", "column": "created_at", "type": "datetime"},
                        {"name": "order_status", "column": "order_status", "type": "integer"},
                        {"name": "is_test", "column": "is_test", "type": "boolean"},
                        {
                            "name": "region",
                            "column": "region_code",
                            "type": "string",
                            "enum_mapping": {
                                "EAST_CHINA": ["华东", "华东区", "East China"],
                                "SOUTH_CHINA": ["华南", "华南区"],
                            },
                        },
                        {
                            "name": "ambiguous_tier",
                            "column": "tier_code",
                            "type": "string",
                            "enum_mapping": {
                                "VIP_A": ["VIP", "高净值"],
                                "VIP_B": ["尊享", "高净值"],
                            },
                        },
                    ],
                    "relationships": [
                        {
                            "name": "shipping_address",
                            "target_entity": "address",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.shipping_address_id = address.address_id",
                        },
                        {
                            "name": "billing_address",
                            "target_entity": "address",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.billing_address_id = address.address_id",
                        },
                        {
                            "name": "to_customer",
                            "target_entity": "core_crm.customer",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.customer_id = customer.customer_id",
                            "is_default": True,
                        },
                        {
                            "name": "order_items",
                            "target_entity": "order_item",
                            "cardinality": "one_to_many",
                            "join_on": "sales_order.order_id = order_item.order_id",
                        },
                    ],
                },
            ],
            "metrics": [
                {
                    "name": "gross_gmv",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "SUM(sales_order.total_amount)",
                },
                {
                    "name": "valid_gmv",
                    "type": "derived",
                    "entity": "sales_order",
                    "base_expression": "SUM(sales_order.total_amount)",
                    "filters": ["sales_order.is_test = 0"],
                },
                {
                    "name": "order_count",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "COUNT(sales_order.order_id)",
                },
            ],
        }
    )
    return build_domain_ir(sales_bundle, imported_irs={"core_crm": crm_ir})


def test_date_literal_for_datetime_is_utc_aware() -> None:
    parsed = _parse_temporal_literal("2026-01-01", "datetime", "created_at")

    assert parsed == datetime(2026, 1, 1, tzinfo=UTC)
    assert parsed.tzinfo is UTC


def test_semantic_query_dsl_schema_constraints_and_defaults() -> None:
    dsl = SemanticQueryDSL.model_validate(
        {
            "metrics": ["valid_gmv"],
            "time_dimension": {"name": "sales_order.order_date"},
        }
    )
    assert dsl.time_dimension is not None
    assert dsl.time_dimension.granularity == "none"
    assert dsl.limit == 500
    assert dsl.dry_run is False
    assert dsl.unshared_dimension_mode == "reject"

    # Reject unknown top-level key
    with pytest.raises(ValidationError):
        SemanticQueryDSL.model_validate({"metrics": ["valid_gmv"], "unknown_key": 123})

    # Reject unknown nested keys
    with pytest.raises(ValidationError):
        TimeDimensionDSL.model_validate({"name": "sales_order.order_date", "extra": True})
    with pytest.raises(ValidationError):
        FilterConditionDSL.model_validate(
            {"field": "sales_order.region", "operator": "eq", "value": "EAST_CHINA", "foo": "bar"}
        )
    with pytest.raises(ValidationError):
        OrderByDSL.model_validate({"field": "valid_gmv", "direction": "desc", "nulls": "last"})

    # Enforce limit bounds 1..5000
    assert SemanticQueryDSL(metrics=["valid_gmv"], limit=1).limit == 1
    assert SemanticQueryDSL(metrics=["valid_gmv"], limit=5000).limit == 5000
    with pytest.raises(ValidationError):
        SemanticQueryDSL(metrics=["valid_gmv"], limit=0)
    with pytest.raises(ValidationError):
        SemanticQueryDSL(metrics=["valid_gmv"], limit=5001)

    # Require at least one metric
    with pytest.raises(ValidationError):
        SemanticQueryDSL(metrics=[])


def test_validator_metric_resolution_and_fuzzy_suggestions() -> None:
    domain_ir = _build_test_domain_ir()

    dsl = SemanticQueryDSL(metrics=["valid_gmv", "crm.active_customers"])
    validated = DSLValidator.validate(dsl, domain_ir)
    assert isinstance(validated, ValidatedDSL)
    assert validated.resolved_metrics["valid_gmv"].name == "valid_gmv"
    assert validated.resolved_metrics["crm.active_customers"].name == "active_customers"

    bad_dsl = SemanticQueryDSL(metrics=["gmv"])
    with pytest.raises(DSLValidationError) as exc_info:
        DSLValidator.validate(bad_dsl, domain_ir)

    err: SelfHealingError = exc_info.value.error
    assert err.error_code == "UNKNOWN_METRIC"
    assert err.http_status == 422
    assert err.retryable_by_agent is True
    suggestions = err.details["suggested_matches"]
    assert 1 <= len(suggestions) <= 3
    assert "valid_gmv" in suggestions


def test_validator_dimension_resolution_forms_and_fuzzy_suggestions() -> None:
    domain_ir = _build_test_domain_ir()

    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        dimensions=[
            "sales_order.region",
            "sales_analytics.sales_order.order_status",
            "core_crm.customer.industry",
            "crm.customer.industry",
            "shipping_address.city",
            "billing_address.city",
            "to_customer.to_region.region_name",
        ],
    )
    validated = DSLValidator.validate(dsl, domain_ir)

    assert validated.resolved_dimensions["sales_order.region"].entity_key == "sales_order"
    assert (
        validated.resolved_dimensions["sales_analytics.sales_order.order_status"].entity_key
        == "sales_order"
    )
    assert (
        validated.resolved_dimensions["core_crm.customer.industry"].entity_key
        == "core_crm.customer"
    )
    assert validated.resolved_dimensions["crm.customer.industry"].entity_key == "core_crm.customer"

    ship_ref = validated.resolved_dimensions["shipping_address.city"]
    bill_ref = validated.resolved_dimensions["billing_address.city"]
    assert ship_ref.entity_key == "address"
    assert bill_ref.entity_key == "address"
    assert [e.name for e in ship_ref.role_path] == ["shipping_address"]
    assert [e.name for e in bill_ref.role_path] == ["billing_address"]

    chained_ref = validated.resolved_dimensions["to_customer.to_region.region_name"]
    assert chained_ref.entity_key == "core_crm.region"
    assert [e.name for e in chained_ref.role_path] == ["to_customer", "to_region"]

    # Non-grain-safe role path (1:N) is rejected
    unsafe_dsl = SemanticQueryDSL(metrics=["valid_gmv"], dimensions=["order_items.sku"])
    with pytest.raises(DSLValidationError) as unsafe_exc:
        DSLValidator.validate(unsafe_dsl, domain_ir)
    assert unsafe_exc.value.error.error_code == "UNREACHABLE_DIMENSION"

    # Unknown dimension returns UNKNOWN_DIMENSION with up to 3 suggested_matches
    bad_dsl = SemanticQueryDSL(metrics=["valid_gmv"], dimensions=["sales_order.regin"])
    with pytest.raises(DSLValidationError) as bad_exc:
        DSLValidator.validate(bad_dsl, domain_ir)
    err = bad_exc.value.error
    assert err.error_code == "UNKNOWN_DIMENSION"
    assert err.http_status == 422
    assert err.retryable_by_agent is True
    assert 1 <= len(err.details["suggested_matches"]) <= 3
    assert "sales_order.region" in err.details["suggested_matches"]


def test_validator_enum_alias_normalization_and_ambiguity() -> None:
    domain_ir = _build_test_domain_ir()

    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        filters=[
            FilterConditionDSL(field="sales_order.region", operator="eq", value=" 华东区 "),
            FilterConditionDSL(field="sales_order.region", operator="neq", value="east china"),
            FilterConditionDSL(
                field="sales_order.region",
                operator="in",
                value=["华东", "华南区"],
            ),
            FilterConditionDSL(
                field="sales_order.region",
                operator="not_in",
                value=["华南"],
            ),
        ],
    )
    validated = DSLValidator.validate(dsl, domain_ir)
    assert [f.value for f in validated.where_filters] == [
        "EAST_CHINA",
        "EAST_CHINA",
        ["EAST_CHINA", "SOUTH_CHINA"],
        ["SOUTH_CHINA"],
    ]
    # Raw DSL remains untouched
    assert dsl.filters[0].value == " 华东区 "

    ambiguous_dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        filters=[
            FilterConditionDSL(
                field="sales_order.ambiguous_tier",
                operator="eq",
                value="高净值",
            )
        ],
    )
    with pytest.raises(DSLValidationError) as exc_info:
        DSLValidator.validate(ambiguous_dsl, domain_ir)
    err = exc_info.value.error
    assert err.error_code == "AMBIGUOUS_ENUM_ALIAS"
    assert err.http_status == 422
    assert err.retryable_by_agent is True


def test_validator_operator_types_and_literal_checks() -> None:
    domain_ir = _build_test_domain_ir()

    # Valid operator combinations
    valid_dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        filters=[
            FilterConditionDSL(field="sales_order.order_status", operator="between", value=[2, 4]),
            FilterConditionDSL(field="sales_order.order_status", operator="in", value=[2, 3]),
            FilterConditionDSL(field="sales_order.order_date", operator="gte", value="2026-01-01"),
            FilterConditionDSL(field="sales_order.region", operator="is_null"),
            FilterConditionDSL(field="sales_order.region", operator="like", value="EAST%"),
        ],
    )
    validated = DSLValidator.validate(valid_dsl, domain_ir)
    assert len(validated.where_filters) == 5

    # between must be 2 elements
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(
                        field="sales_order.order_status", operator="between", value=[1]
                    )
                ],
            ),
            domain_ir,
        )

    # in / not_in must be non-empty and <= 500 elements
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[FilterConditionDSL(field="sales_order.order_status", operator="in", value=[])],
            ),
            domain_ir,
        )
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(
                        field="sales_order.order_status",
                        operator="not_in",
                        value=list(range(501)),
                    )
                ],
            ),
            domain_ir,
        )

    # is_null / is_not_null forbid non-null value
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(
                        field="sales_order.region", operator="is_not_null", value="EAST_CHINA"
                    )
                ],
            ),
            domain_ir,
        )

    # Malformed numeric literal
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(
                        field="sales_order.order_status", operator="gt", value="not_a_number"
                    )
                ],
            ),
            domain_ir,
        )

    # Malformed date literal
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(
                        field="sales_order.order_date", operator="gte", value="2026-02-30"
                    )
                ],
            ),
            domain_ir,
        )


def test_validator_metric_filter_routing_and_restrictions() -> None:
    domain_ir = _build_test_domain_ir()

    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        filters=[
            FilterConditionDSL(field="sales_order.region", operator="eq", value="EAST_CHINA"),
            FilterConditionDSL(field="valid_gmv", operator="gt", value=100000),
        ],
    )
    validated = DSLValidator.validate(dsl, domain_ir)
    assert len(validated.where_filters) == 1
    assert len(validated.having_filters) == 1
    assert validated.having_filters[0].field == "valid_gmv"
    assert validated.having_filters[0].target == "having"
    assert validated.having_filters[0].metric is not None

    # Reject scope_entity on metric HAVING filter
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(
                        field="valid_gmv",
                        operator="gt",
                        value=1000,
                        scope_entity="sales_order",
                    )
                ],
            ),
            domain_ir,
        )

    # Reject like on metric HAVING filter
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                filters=[
                    FilterConditionDSL(field="valid_gmv", operator="like", value="%100%")
                ],
            ),
            domain_ir,
        )


def test_validator_dimension_granularity_suffix_and_order_by() -> None:
    domain_ir = _build_test_domain_ir()

    # Valid secondary time breakdown & order_by
    dsl = SemanticQueryDSL(
        metrics=["valid_gmv"],
        dimensions=["sales_order.order_date:month", "sales_order.region"],
        time_dimension=TimeDimensionDSL(
            name="sales_order.created_at",
            granularity="day",
            date_range=["2026-01-01", "2026-01-31"],
        ),
        order_by=[
            OrderByDSL(field="sales_order.created_at", direction="asc"),
            OrderByDSL(field="valid_gmv", direction="desc"),
        ],
    )
    validated = DSLValidator.validate(dsl, domain_ir)
    assert validated.resolved_dimensions["sales_order.order_date:month"].granularity == "month"
    assert validated.time_spec is not None
    assert validated.time_spec.granularity == "day"

    # Reject non-date dimension with :month suffix
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                dimensions=["sales_order.region:month"],
            ),
            domain_ir,
        )

    # Reject time_dimension.name in order_by when granularity == "none"
    with pytest.raises(DSLValidationError):
        DSLValidator.validate(
            SemanticQueryDSL(
                metrics=["valid_gmv"],
                time_dimension=TimeDimensionDSL(
                    name="sales_order.order_date",
                    granularity="none",
                    date_range=["2026-01-01", "2026-01-31"],
                ),
                order_by=[OrderByDSL(field="sales_order.order_date", direction="asc")],
            ),
            domain_ir,
        )
