from __future__ import annotations

import json
import math

import pytest

from semantic_layer.domain.ir import (
    CARDINALITY_WEIGHTS,
    REVERSE_CARDINALITY,
    DomainIR,
    build_domain_ir,
)
from semantic_layer.domain.yaml_schema import DomainBundle


def _make_crm_bundle() -> DomainBundle:
    return DomainBundle.model_validate(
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
                    "physical_source": {"table": "dim_customer"},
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
                    "expression": "COUNT(DISTINCT customer_id)",
                }
            ],
        }
    )


def _make_sales_bundle() -> DomainBundle:
    return DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales_analytics",
            "display_name": "Sales Analytics",
            "datasource": "prod_doris",
            "timezone": "Asia/Shanghai",
            "imports": [{"domain": "core_crm", "alias": "crm"}],
            "entities": [
                {
                    "name": "order_header_ext",
                    "primary_key": "order_id",
                    "dimensions": [{"name": "channel", "column": "channel", "type": "string"}],
                },
                {
                    "name": "order_item",
                    "primary_key": "item_id",
                    "dimensions": [{"name": "sku", "column": "sku", "type": "string"}],
                },
                {
                    "name": "tag",
                    "primary_key": "tag_id",
                    "dimensions": [{"name": "tag_name", "column": "tag_name", "type": "string"}],
                },
                {
                    "name": "sales_order",
                    "primary_key": "order_id",
                    "default_time_dimension": "order_date",
                    "physical_source": {"table": "fact_sales_order"},
                    "measures": [
                        {"name": "total_amount", "column": "total_amount", "type": "decimal"}
                    ],
                    "dimensions": [
                        {"name": "order_date", "column": "dt", "type": "date"},
                        {
                            "name": "region",
                            "column": "region_code",
                            "type": "string",
                            "enum_mapping": {"EAST_CHINA": ["华东", "华东区"]},
                        },
                    ],
                    "relationships": [
                        {
                            "name": "to_ext",
                            "target_entity": "order_header_ext",
                            "cardinality": "one_to_one",
                            "join_on": "sales_order.order_id = order_header_ext.order_id",
                        },
                        {
                            "name": "to_customer_default",
                            "target_entity": "core_crm.customer",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.customer_id = customer.customer_id",
                            "is_default": True,
                        },
                        {
                            "name": "to_customer_alt",
                            "target_entity": "crm.customer",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.billing_customer_id = customer.customer_id",
                            "priority": -0.25,
                        },
                        {
                            "name": "to_items",
                            "target_entity": "order_item",
                            "cardinality": "one_to_many",
                            "join_on": "sales_order.order_id = order_item.order_id",
                        },
                        {
                            "name": "to_tags",
                            "target_entity": "tag",
                            "cardinality": "many_to_many",
                            "join_on": "sales_order.order_id = tag.order_id",
                            "is_default": True,
                            "exclude_from_auto_path": True,
                        },
                    ],
                },
            ],
            "metrics": [
                {
                    "name": "gross_gmv",
                    "type": "atomic",
                    "entity": "sales_order",
                    "expression": "SUM(total_amount)",
                    "unit": "CNY",
                }
            ],
        }
    )


def test_cardinality_constants_match_spec() -> None:
    assert CARDINALITY_WEIGHTS == {
        "one_to_one": 1.0,
        "many_to_one": 2.0,
        "one_to_many": 100.0,
        "many_to_many": math.inf,
    }
    assert REVERSE_CARDINALITY == {
        "one_to_one": "one_to_one",
        "many_to_one": "one_to_many",
        "one_to_many": "many_to_one",
        "many_to_many": "many_to_many",
    }


def test_build_domain_ir_generates_asymmetric_weighted_multigraph_edges() -> None:
    crm_ir = build_domain_ir(_make_crm_bundle())
    sales_ir = build_domain_ir(_make_sales_bundle(), imported_irs={"core_crm": crm_ir})

    forward_edges = {
        edge.name: edge for edge in sales_ir.edges_from("sales_order") if not edge.is_reverse
    }
    assert set(forward_edges) == {
        "to_ext",
        "to_customer_default",
        "to_customer_alt",
        "to_items",
        "to_tags",
    }

    assert forward_edges["to_ext"].cardinality == "one_to_one"
    assert forward_edges["to_ext"].weight == pytest.approx(1.0)
    assert forward_edges["to_ext"].target_entity == "order_header_ext"

    assert forward_edges["to_customer_default"].cardinality == "many_to_one"
    assert forward_edges["to_customer_default"].weight == pytest.approx(1.9)
    assert forward_edges["to_customer_default"].target_entity == "core_crm.customer"

    assert forward_edges["to_customer_alt"].cardinality == "many_to_one"
    assert forward_edges["to_customer_alt"].weight == pytest.approx(1.75)
    assert forward_edges["to_customer_alt"].target_entity == "core_crm.customer"

    assert forward_edges["to_items"].cardinality == "one_to_many"
    assert forward_edges["to_items"].weight == pytest.approx(100.0)

    assert forward_edges["to_tags"].cardinality == "many_to_many"
    assert math.isinf(forward_edges["to_tags"].weight)
    assert forward_edges["to_tags"].exclude_from_auto_path is True

    # Auto-generated reverse edges
    rev_from_customer = [
        edge
        for edge in sales_ir.edges_from("core_crm.customer")
        if edge.is_reverse and edge.target_entity == "sales_order"
    ]
    assert len(rev_from_customer) == 2
    assert all(edge.cardinality == "one_to_many" for edge in rev_from_customer)
    assert all(edge.weight == pytest.approx(100.0) for edge in rev_from_customer)

    rev_from_item = [
        edge for edge in sales_ir.edges_from("order_item") if edge.is_reverse
    ]
    assert len(rev_from_item) == 1
    assert rev_from_item[0].cardinality == "many_to_one"
    assert rev_from_item[0].weight == pytest.approx(2.0)

    rev_from_tag = [edge for edge in sales_ir.edges_from("tag") if edge.is_reverse]
    assert len(rev_from_tag) == 1
    assert rev_from_tag[0].cardinality == "many_to_many"
    assert math.isinf(rev_from_tag[0].weight)
    assert rev_from_tag[0].exclude_from_auto_path is True


def test_build_domain_ir_explicit_priority_overrides_default_offset() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "prod_doris",
            "entities": [
                {"name": "dim_a", "primary_key": "id"},
                {
                    "name": "fact",
                    "primary_key": "id",
                    "relationships": [
                        {
                            "name": "to_a",
                            "target_entity": "dim_a",
                            "cardinality": "many_to_one",
                            "join_on": "fact.a_id = dim_a.id",
                            "is_default": True,
                            "priority": -0.3,
                        }
                    ],
                },
            ],
        }
    )
    ir = build_domain_ir(bundle)
    forward = next(e for e in ir.edges_from("fact") if not e.is_reverse)
    assert forward.weight == pytest.approx(1.7)


def test_resolve_local_and_imported_entities_and_metrics_by_domain_and_alias() -> None:
    crm_ir = build_domain_ir(_make_crm_bundle())
    sales_ir = build_domain_ir(_make_sales_bundle(), imported_irs={"core_crm": crm_ir})

    # Local entity & metric (bare and domain-qualified)
    assert sales_ir.resolve_entity("sales_order") is not None
    assert sales_ir.resolve_entity("sales_analytics.sales_order") is sales_ir.resolve_entity(
        "sales_order"
    )
    assert sales_ir.resolve_metric("gross_gmv") is not None
    assert sales_ir.resolve_metric("sales_analytics.gross_gmv") is sales_ir.resolve_metric(
        "gross_gmv"
    )

    # Imported entity & metric via canonical domain name AND alias
    cust_by_domain = sales_ir.resolve_entity("core_crm.customer")
    cust_by_alias = sales_ir.resolve_entity("crm.customer")
    assert cust_by_domain is not None
    assert cust_by_domain is cust_by_alias
    assert cust_by_domain.domain == "core_crm"
    assert "industry" in cust_by_domain.dimensions

    metric_by_domain = sales_ir.resolve_metric("core_crm.active_customers")
    metric_by_alias = sales_ir.resolve_metric("crm.active_customers")
    assert metric_by_domain is not None
    assert metric_by_domain is metric_by_alias
    assert metric_by_domain.domain == "core_crm"

    # Imported symbols must remain qualified and unimported domains must not resolve
    assert sales_ir.resolve_entity("customer") is None
    assert sales_ir.resolve_metric("active_customers") is None
    assert sales_ir.resolve_entity("other_domain.customer") is None

    # Imported internal edges are also reachable via alias or domain
    crm_edges = sales_ir.edges_from("crm.customer")
    assert any(
        not e.is_reverse and e.target_entity == "core_crm.region" for e in crm_edges
    )


def test_domain_ir_strict_rfc8259_json_round_trip() -> None:
    crm_ir = build_domain_ir(_make_crm_bundle())
    sales_ir = build_domain_ir(
        _make_sales_bundle(),
        imported_irs={"core_crm": crm_ir},
        tenant_id="tenant-a",
    )

    payload = sales_ir.to_dict()
    assert payload["tenant_id"] == "tenant-a"
    assert "allowed_tenants" not in payload
    encoded_edges = [e for e in payload["edges"] if e["cardinality"] == "many_to_many"]
    assert len(encoded_edges) == 2
    assert all(e["weight"] == "inf" for e in encoded_edges)

    # Must be strict RFC 8259 JSON (PostgreSQL JSONB compatible, no NaN/Infinity tokens)
    json_text = json.dumps(payload, allow_nan=False)
    decoded = json.loads(json_text)
    restored = DomainIR.from_dict(decoded)

    assert restored == sales_ir
    assert restored.tenant_id == "tenant-a"
    restored_m2m = [e for e in restored.edges_from("sales_order") if e.name == "to_tags"]
    assert len(restored_m2m) == 1
    assert math.isinf(restored_m2m[0].weight)
    assert restored.resolve_entity("crm.customer") is not None
    assert restored.resolve_metric("crm.active_customers") is not None


def test_domain_ir_carries_exploratory_policy_and_round_trips() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "exploratory_queries": {"enabled": True, "max_limit": 100},
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "exploratory": {
                        "enabled": True,
                        "mandatory_filters": [
                            {"name": "exclude_test", "field": "is_test", "operator": "eq", "value": 0}
                        ],
                    },
                    "measures": [
                        {"name": "amount", "column": "amount", "type": "decimal", "allow_exploratory": True}
                    ],
                    "dimensions": [
                        {"name": "is_test", "column": "is_test", "type": "integer"}
                    ],
                }
            ],
        }
    )

    ir = build_domain_ir(bundle)
    assert ir.exploratory_queries.enabled is True
    assert ir.entities["orders"].exploratory.enabled is True
    assert ir.entities["orders"].measures["amount"].allow_exploratory is True
    assert DomainIR.from_dict(ir.to_dict()) == ir
