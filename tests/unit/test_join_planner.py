from __future__ import annotations

import hashlib
import re

import pytest
from sqlglot import exp

from semantic_layer.compiler.join_planner import (
    JoinPathPlanner,
    JoinPlan,
    JoinTreeNode,
)
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.domain.dsl_validator import ResolvedDimensionRef
from semantic_layer.domain.ir import DomainIR, build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _build_ecommerce_ir() -> DomainIR:
    crm_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "core_crm",
            "datasource": "prod_pg",
            "entities": [
                {
                    "name": "region",
                    "primary_key": "region_id",
                    "physical_source": {"table": "dim.dim_region"},
                    "dimensions": [
                        {"name": "region_name", "column": "region_name", "type": "string"}
                    ],
                },
                {
                    "name": "customer",
                    "primary_key": "customer_id",
                    "physical_source": {"table": "dim.dim_customer"},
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
        }
    )
    crm_ir = build_domain_ir(crm_bundle)

    sales_bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "prod_pg",
            "imports": [{"domain": "core_crm", "alias": "crm"}],
            "entities": [
                {
                    "name": "address",
                    "primary_key": "address_id",
                    "physical_source": {"table": "dim.dim_address"},
                    "dimensions": [
                        {"name": "city", "column": "city", "type": "string"},
                    ],
                },
                {
                    "name": "channel",
                    "primary_key": "channel_id",
                    "physical_source": {"table": "dim.dim_channel"},
                    "dimensions": [
                        {"name": "channel_name", "column": "channel_name", "type": "string"},
                    ],
                },
                {
                    "name": "order_item",
                    "primary_key": "item_id",
                    "physical_source": {"table": "dwd.fact_order_item"},
                    "dimensions": [
                        {"name": "sku", "column": "sku", "type": "string"},
                    ],
                },
                {
                    "name": "isolated",
                    "primary_key": "id",
                    "physical_source": {"table": "dim.dim_isolated"},
                    "dimensions": [
                        {"name": "label", "column": "label", "type": "string"},
                    ],
                },
                {
                    "name": "sales_order",
                    "primary_key": "order_id",
                    "physical_source": {"table": "dwd.fact_sales_order"},
                    "dimensions": [
                        {"name": "order_date", "column": "dt", "type": "date"},
                    ],
                    "relationships": [
                        {
                            "name": "to_customer",
                            "target_entity": "core_crm.customer",
                            "cardinality": "many_to_one",
                            "join_on": (
                                "sales_order.tenant_id = core_crm.customer.tenant_id "
                                "AND sales_order.customer_id = customer.customer_id"
                            ),
                            "is_default": True,
                            "description": "Primary order customer",
                        },
                        {
                            "name": "to_billing_customer",
                            "target_entity": "crm.customer",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.billing_customer_id = customer.customer_id",
                            "description": "Billing customer",
                        },
                        {
                            "name": "shipping_address",
                            "target_entity": "address",
                            "cardinality": "many_to_one",
                            "join_on": (
                                "sales_order.shipping_address_id = address.address_id "
                                "AND address.address_type = 'SHIPPING'"
                            ),
                            "description": "Shipping address",
                        },
                        {
                            "name": "billing_address",
                            "target_entity": "address",
                            "cardinality": "many_to_one",
                            "join_on": (
                                "sales_order.billing_address_id = address.address_id "
                                "AND address.address_type = 'BILLING'"
                            ),
                            "description": "Billing address",
                        },
                        {
                            "name": "to_channel_excluded",
                            "target_entity": "channel",
                            "cardinality": "many_to_one",
                            "join_on": "sales_order.channel_id = channel.channel_id",
                            "exclude_from_auto_path": True,
                        },
                        {
                            "name": "to_items",
                            "target_entity": "order_item",
                            "cardinality": "one_to_many",
                            "join_on": "sales_order.order_id = order_item.order_id",
                        },
                    ],
                },
            ],
        }
    )
    return build_domain_ir(sales_bundle, imported_irs={"core_crm": crm_ir})


def test_role_qualified_fields_lock_exact_paths_and_aliases() -> None:
    domain_ir = _build_ecommerce_ir()
    sales_order = domain_ir.resolve_entity("sales_order")
    assert sales_order is not None
    to_customer_edge = next(
        e for e in domain_ir.edges_from("sales_order") if e.name == "to_customer"
    )
    to_region_edge = next(
        e for e in domain_ir.edges_from("core_crm.customer") if e.name == "to_region"
    )
    region_ent = domain_ir.resolve_entity("core_crm.region")
    assert region_ent is not None

    resolved_region_ref = ResolvedDimensionRef(
        raw="to_customer.to_region.region_name",
        dimension_ref="to_customer.to_region.region_name",
        entity_key="core_crm.region",
        entity=region_ent,
        dimension=region_ent.dimensions["region_name"],
        role_path=(to_customer_edge, to_region_edge),
    )

    plan = JoinPathPlanner.plan_for_grain(
        root_entity="sales_order",
        field_refs=[
            "shipping_address.city",
            "billing_address.city",
            resolved_region_ref,
            "to_channel_excluded.channel_name",
            "sales_order.order_date",
        ],
        join_hints={},
        domain_ir=domain_ir,
    )

    assert isinstance(plan, JoinPlan)
    assert plan.root.alias == "t_sales_order"
    assert plan.alias_for("sales_order.order_date") == "t_sales_order"
    assert plan.alias_for("shipping_address.city") == "t_shipping_address"
    assert plan.alias_for("billing_address.city") == "t_billing_address"
    assert plan.alias_for(resolved_region_ref) == "t_to_customer__to_region"
    assert plan.alias_for("to_channel_excluded.channel_name") == "t_to_channel_excluded"

    join_aliases = [node.alias for node in plan.joins]
    assert "t_shipping_address" in join_aliases
    assert "t_billing_address" in join_aliases
    assert "t_to_customer" in join_aliases
    assert "t_to_customer__to_region" in join_aliases
    assert "t_to_channel_excluded" in join_aliases
    assert len(join_aliases) == len(set(join_aliases))


def test_prefix_tree_deduplication_shares_intermediate_nodes() -> None:
    domain_ir = _build_ecommerce_ir()

    plan = JoinPathPlanner.plan_for_grain(
        root_entity="sales_order",
        field_refs=[
            "to_customer.industry",
            "to_customer.to_region.region_name",
        ],
        join_hints={},
        domain_ir=domain_ir,
    )

    aliases = [node.alias for node in plan.joins]
    assert aliases == ["t_to_customer", "t_to_customer__to_region"]
    assert plan.alias_for("to_customer.industry") == "t_to_customer"
    assert plan.alias_for("to_customer.to_region.region_name") == "t_to_customer__to_region"

    region_node = plan.joins[1]
    assert isinstance(region_node, JoinTreeNode)
    assert region_node.parent_alias == "t_to_customer"


def test_join_hints_locks_multihop_path_and_rejects_invalid_or_fanout_hints() -> None:
    domain_ir = _build_ecommerce_ir()

    # Hint with root prefix overrides default path (to_billing_customer -> to_region)
    plan_prefixed = JoinPathPlanner.plan_for_grain(
        root_entity="sales_order",
        field_refs=["core_crm.region.region_name"],
        join_hints={"core_crm.region": "sales_order.to_billing_customer.to_region"},
        domain_ir=domain_ir,
    )
    assert [n.alias for n in plan_prefixed.joins] == [
        "t_to_billing_customer",
        "t_to_billing_customer__to_region",
    ]
    assert plan_prefixed.alias_for("core_crm.region.region_name") == (
        "t_to_billing_customer__to_region"
    )

    # Hint without root prefix also works (using unqualified alias "crm.region" or "channel")
    plan_unprefixed = JoinPathPlanner.plan_for_grain(
        root_entity="sales_order",
        field_refs=["crm.region.region_name", "channel.channel_name"],
        join_hints={
            "crm.region": "to_billing_customer.to_region",
            "channel": "to_channel_excluded",
        },
        domain_ir=domain_ir,
    )
    assert plan_unprefixed.alias_for("crm.region.region_name") == (
        "t_to_billing_customer__to_region"
    )
    assert plan_unprefixed.alias_for("channel.channel_name") == "t_to_channel_excluded"

    # Reject fan-out hint
    with pytest.raises(DSLValidationError) as fanout_exc:
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["order_item.sku"],
            join_hints={"order_item": "sales_order.to_items"},
            domain_ir=domain_ir,
        )
    assert fanout_exc.value.error.error_code in {"INVALID_JOIN_HINT", "UNREACHABLE_DIMENSION"}

    # Reject nonexistent edge in hint
    with pytest.raises(DSLValidationError):
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["core_crm.region.region_name"],
            join_hints={"core_crm.region": "sales_order.nonexistent.to_region"},
            domain_ir=domain_ir,
        )

    # Reject hint ending at wrong target entity
    with pytest.raises(DSLValidationError):
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["core_crm.region.region_name"],
            join_hints={"core_crm.region": "sales_order.to_customer"},
            domain_ir=domain_ir,
        )


def test_yen_k2_picks_lower_cost_default_and_handles_ties_and_unreachable() -> None:
    domain_ir = _build_ecommerce_ir()

    # 1. Strictly lower cost wins: to_customer has is_default=True (1.9 vs 2.0)
    plan = JoinPathPlanner.plan_for_grain(
        root_entity="sales_order",
        field_refs=["crm.region.region_name"],
        join_hints={},
        domain_ir=domain_ir,
    )
    assert [n.alias for n in plan.joins] == ["t_to_customer", "t_to_customer__to_region"]

    # 2. Equal-cost parallel edges (shipping_address vs billing_address both 2.0) -> AMBIGUOUS_JOIN_PATH
    with pytest.raises(DSLValidationError) as tie_exc:
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["address.city"],
            join_hints={},
            domain_ir=domain_ir,
        )
    assert tie_exc.value.error.error_code == "AMBIGUOUS_JOIN_PATH"
    candidates = tie_exc.value.error.details["candidate_paths"]
    assert len(candidates) == 2
    candidate_strs = {c["path"] for c in candidates}
    assert candidate_strs == {"sales_order.shipping_address", "sales_order.billing_address"}

    # 3. Reverse edge (1:N reversed -> N:1) allows order_item -> sales_order -> customer
    rev_plan = JoinPathPlanner.plan_for_grain(
        root_entity="order_item",
        field_refs=["crm.customer.industry"],
        join_hints={},
        domain_ir=domain_ir,
    )
    assert [n.edge.name for n in rev_plan.joins if n.edge is not None] == [
        "__rev_sales_order_to_items",
        "to_customer",
    ]

    # 4. Excluded from auto path -> UNREACHABLE_DIMENSION (not fanout)
    with pytest.raises(DSLValidationError) as excl_exc:
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["channel.channel_name"],
            join_hints={},
            domain_ir=domain_ir,
        )
    assert excl_exc.value.error.error_code == "UNREACHABLE_DIMENSION"
    assert excl_exc.value.error.details["reachable_via_fanout"] is False

    # 5. Reachable only via 1:N -> UNREACHABLE_DIMENSION with reachable_via_fanout=True
    with pytest.raises(DSLValidationError) as fanout_exc:
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["order_item.sku"],
            join_hints={},
            domain_ir=domain_ir,
        )
    assert fanout_exc.value.error.error_code == "UNREACHABLE_DIMENSION"
    assert fanout_exc.value.error.details["reachable_via_fanout"] is True

    # 6. Completely disconnected entity -> UNREACHABLE_DIMENSION with reachable_via_fanout=False
    with pytest.raises(DSLValidationError) as iso_exc:
        JoinPathPlanner.plan_for_grain(
            root_entity="sales_order",
            field_refs=["isolated.label"],
            join_hints={},
            domain_ir=domain_ir,
        )
    assert iso_exc.value.error.error_code == "UNREACHABLE_DIMENSION"
    assert iso_exc.value.error.details["reachable_via_fanout"] is False


def test_yen_k2_detects_equal_cost_multihop_tie() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "diamond",
            "datasource": "prod_pg",
            "entities": [
                {
                    "name": "target_dim",
                    "primary_key": "id",
                    "dimensions": [{"name": "label", "column": "label", "type": "string"}],
                },
                {
                    "name": "left_mid",
                    "primary_key": "id",
                    "relationships": [
                        {
                            "name": "to_target",
                            "target_entity": "target_dim",
                            "cardinality": "many_to_one",
                            "join_on": "left_mid.t_id = target_dim.id",
                        }
                    ],
                },
                {
                    "name": "right_mid",
                    "primary_key": "id",
                    "relationships": [
                        {
                            "name": "to_target",
                            "target_entity": "target_dim",
                            "cardinality": "many_to_one",
                            "join_on": "right_mid.t_id = target_dim.id",
                        }
                    ],
                },
                {
                    "name": "fact",
                    "primary_key": "id",
                    "relationships": [
                        {
                            "name": "to_left",
                            "target_entity": "left_mid",
                            "cardinality": "many_to_one",
                            "join_on": "fact.l_id = left_mid.id",
                        },
                        {
                            "name": "to_right",
                            "target_entity": "right_mid",
                            "cardinality": "many_to_one",
                            "join_on": "fact.r_id = right_mid.id",
                        },
                    ],
                },
            ],
        }
    )
    ir = build_domain_ir(bundle)

    with pytest.raises(DSLValidationError) as exc_info:
        JoinPathPlanner.plan_for_grain(
            root_entity="fact",
            field_refs=["target_dim.label"],
            join_hints={},
            domain_ir=ir,
        )
    assert exc_info.value.error.error_code == "AMBIGUOUS_JOIN_PATH"
    paths = {c["path"] for c in exc_info.value.error.details["candidate_paths"]}
    assert paths == {"fact.to_left.to_target", "fact.to_right.to_target"}


def test_long_alias_truncation_uses_deterministic_8char_sha1_suffix() -> None:
    r1 = "very_long_relationship_name_alpha_segment"
    r2 = "very_long_relationship_name_beta_segment"
    r3 = "very_long_relationship_name_gamma_segment"

    raw_a = f"t_{r1}__{r2}"
    expected_hash_a = hashlib.sha1(raw_a.encode("utf-8")).hexdigest()[:8]

    alias_a1 = JoinPathPlanner._make_alias((r1, r2))
    alias_a2 = JoinPathPlanner._make_alias((r1, r2))
    alias_b = JoinPathPlanner._make_alias((r1, r3))

    assert alias_a1 == alias_a2
    assert len(alias_a1) == 63
    assert alias_a1.endswith(f"_{expected_hash_a}")
    assert re.fullmatch(r"t_[a-z0-9_]+_[0-9a-f]{8}", alias_a1)
    assert alias_a1 != alias_b
    assert len(alias_b) == 63


def test_join_on_rewriting_handles_composite_keys_and_constant_discriminators() -> None:
    domain_ir = _build_ecommerce_ir()
    plan = JoinPathPlanner.plan_for_grain(
        root_entity="sales_order",
        field_refs=[
            "shipping_address.city",
            "to_customer.to_region.region_name",
        ],
        join_hints={},
        domain_ir=domain_ir,
    )

    by_alias = {node.alias: node for node in plan.joins}

    # Composite key + imported qualifier (core_crm.customer)
    cust_on = by_alias["t_to_customer"].join_on_ast
    assert cust_on is not None
    assert isinstance(cust_on, exp.And)
    cust_sql = cust_on.sql(dialect="postgres")
    assert "t_sales_order.tenant_id = t_to_customer.tenant_id" in cust_sql
    assert "t_sales_order.customer_id = t_to_customer.customer_id" in cust_sql
    assert "core_crm" not in cust_sql

    # Multi-hop second edge binds parent_alias=t_to_customer and node_alias=t_to_customer__to_region
    reg_on = by_alias["t_to_customer__to_region"].join_on_ast
    assert reg_on is not None
    assert reg_on.sql(dialect="postgres") == (
        "t_to_customer.region_id = t_to_customer__to_region.region_id"
    )

    # Target-side constant discriminator preserved and bound to node_alias
    ship_on = by_alias["t_shipping_address"].join_on_ast
    assert ship_on is not None
    ship_sql = ship_on.sql(dialect="postgres")
    assert "t_sales_order.shipping_address_id = t_shipping_address.address_id" in ship_sql
    assert "t_shipping_address.address_type = 'SHIPPING'" in ship_sql
