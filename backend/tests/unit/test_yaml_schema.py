from __future__ import annotations

import pytest
from pydantic import ValidationError

from semantic_layer.domain.yaml_schema import (
    DataSourceYAMLConfig,
    DomainBundle,
    MetricDef,
    PhysicalSource,
)


def test_valid_domain_bundle_parses_all_six_asset_classes() -> None:
    raw = {
        "version": "1.0",
        "domain": "sales_analytics",
        "display_name": "销售分析域",
        "datasource": "prod_doris",
        "timezone": "Asia/Shanghai",
        "imports": [{"domain": "core_crm", "alias": "crm"}],
        "entities": [
            {
                "name": "sales_order",
                "display_name": "销售订单",
                "description": "订单主表",
                "physical_source": {
                    "table": "dwd.fact_sales_order",
                    "partition": {
                        "column": "dt",
                        "dimension": "order_date",
                        "physical_format": "date",
                        "require_filter": True,
                        "max_range_days": 366,
                        "assume_no_future_partitions": False,
                        "derived_from": {
                            "dimension": "created_at",
                            "buffer_days_before": 1,
                            "buffer_days_after": 1,
                        },
                    },
                },
                "primary_key": "order_id",
                "default_time_dimension": "order_date",
                "caveats": ["统计销售额时默认应排除测试订单（is_test = 0）"],
                "rls_policies": [
                    {
                        "name": "tenant_iso",
                        "column": "tenant_id",
                        "context_key": "tenant_id",
                        "operator": "eq",
                        "bypass_roles": ["platform_super_admin"],
                    },
                    {
                        "name": "org_iso",
                        "column": "dept_id",
                        "context_key": "org_scopes",
                        "operator": "in",
                        "bypass_roles": ["finance_global_auditor"],
                    },
                ],
                "measures": [
                    {
                        "name": "total_amount",
                        "column": "total_amount",
                        "type": "decimal",
                        "description": "订单总金额",
                    }
                ],
                "dimensions": [
                    {"name": "order_date", "column": "dt", "type": "date"},
                    {"name": "created_at", "column": "created_at", "type": "datetime"},
                    {"name": "is_test", "column": "is_test", "type": "integer", "hidden": True},
                    {
                        "name": "region",
                        "column": "region_code",
                        "type": "string",
                        "allow_live_lookup": False,
                        "enum_mapping": {"EAST_CHINA": ["华东", "华东区"]},
                    },
                    {
                        "name": "customer_phone",
                        "column": "mobile",
                        "type": "string",
                        "sensitivity": "pii_mask",
                    },
                ],
                "relationships": [
                    {
                        "name": "to_customer",
                        "target_entity": "core_crm.customer",
                        "cardinality": "many_to_one",
                        "join_on": "sales_order.customer_id = customer.customer_id",
                        "join_type": "left",
                        "is_default": True,
                        "priority": -0.1,
                        "exclude_from_auto_path": False,
                    },
                    {
                        "name": "to_parent_order",
                        "target_entity": "sales_order",
                        "cardinality": "many_to_one",
                        "join_on": "sales_order.parent_order_id = sales_order.order_id",
                        "exclude_from_auto_path": True,
                        "max_depth": 3,
                    },
                ],
            },
            {
                "name": "active_customer_view",
                "primary_key": "customer_id",
                "physical_source": {
                    "virtual_view": "SELECT customer_id FROM dwd.dim_customer WHERE is_deleted = 0",
                },
                "dimensions": [{"name": "customer_id", "column": "customer_id", "type": "string"}],
            },
        ],
        "metrics": [
            {
                "name": "gross_gmv",
                "display_name": "订单总额",
                "type": "atomic",
                "entity": "sales_order",
                "expression": "SUM(total_amount)",
                "unit": "CNY",
            },
            {
                "name": "gross_order_count",
                "type": "atomic",
                "entity": "sales_order",
                "expression": "COUNT(order_id)",
            },
            {
                "name": "valid_order_count",
                "type": "derived",
                "base_metric": "gross_order_count",
                "filters": ["is_test = 0"],
            },
            {
                "name": "valid_gmv",
                "type": "derived",
                "entity": "sales_order",
                "base_expression": "SUM(sales_order.total_amount)",
                "filters": ["sales_order.is_test = 0"],
            },
            {
                "name": "aov",
                "type": "composite",
                "expression": "valid_gmv / valid_order_count",
                "non_additive": True,
                "unit": "CNY",
            },
        ],
        "glossary": [
            {
                "term": "GMV",
                "synonyms": ["成交额"],
                "mapped_metrics": ["valid_gmv"],
                "definition": "有效成交额",
            }
        ],
        "verified_queries": [
            {
                "id": "vq_1",
                "question": "华东区有效成交额",
                "dsl": {"metrics": ["valid_gmv"], "dimensions": ["sales_order.region"]},
            }
        ],
    }
    bundle = DomainBundle.model_validate(raw)
    assert bundle.domain == "sales_analytics"
    assert bundle.imports[0].alias == "crm"
    assert bundle.entities[0].physical_source is not None
    assert bundle.entities[0].physical_source.partition is not None
    assert bundle.entities[0].physical_source.partition.derived_from is not None
    assert bundle.entities[0].physical_source.partition.derived_from.buffer_days_before == 1
    assert bundle.entities[0].dimensions[2].hidden is True
    assert bundle.entities[0].dimensions[3].enum_mapping == {"EAST_CHINA": ["华东", "华东区"]}
    assert bundle.entities[0].dimensions[4].sensitivity == "pii_mask"
    assert bundle.entities[0].relationships[0].priority == -0.1
    assert bundle.entities[0].relationships[1].max_depth == 3
    assert bundle.metrics[4].non_additive is True
    assert len(bundle.glossary) == 1
    assert len(bundle.verified_queries) == 1


def test_physical_source_forbids_both_table_and_virtual_view() -> None:
    with pytest.raises(ValidationError):
        PhysicalSource.model_validate({"table": "t", "virtual_view": "SELECT 1"})


def test_physical_source_forbids_neither_table_nor_virtual_view() -> None:
    with pytest.raises(ValidationError):
        PhysicalSource.model_validate({})


@pytest.mark.parametrize(
    "payload",
    [
        # atomic missing entity or expression
        {"name": "m", "type": "atomic", "entity": "e"},
        {"name": "m", "type": "atomic", "expression": "SUM(x)"},
        # atomic mixing incompatible fields
        {
            "name": "m",
            "type": "atomic",
            "entity": "e",
            "expression": "SUM(x)",
            "base_metric": "other",
        },
        {
            "name": "m",
            "type": "atomic",
            "entity": "e",
            "expression": "SUM(x)",
            "filters": ["y = 1"],
        },
        # derived missing base_metric or entity + base_expression
        {"name": "m", "type": "derived", "filters": ["x = 1"]},
        {"name": "m", "type": "derived", "base_expression": "SUM(x)", "filters": ["x = 1"]},
        # derived mixing incompatible fields
        {
            "name": "m",
            "type": "derived",
            "base_metric": "b",
            "entity": "e",
            "base_expression": "SUM(x)",
            "filters": ["x = 1"],
        },
        {
            "name": "m",
            "type": "derived",
            "base_metric": "b",
            "expression": "SUM(x)",
            "filters": ["x = 1"],
        },
        # composite missing expression or mixing incompatible fields
        {"name": "m", "type": "composite"},
        {"name": "m", "type": "composite", "expression": "a / b", "entity": "e"},
        {"name": "m", "type": "composite", "expression": "a / b", "base_metric": "a"},
        {"name": "m", "type": "composite", "expression": "a / b", "filters": ["x = 1"]},
    ],
)
def test_metric_def_validation_rejects_invalid_combinations(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MetricDef.model_validate(payload)


def test_models_forbid_unknown_extra_fields() -> None:
    with pytest.raises(ValidationError):
        DomainBundle.model_validate(
            {
                "version": "1.0",
                "domain": "sales",
                "datasource": "prod_doris",
                "unexpected_top_key": True,
            }
        )

    with pytest.raises(ValidationError):
        DomainBundle.model_validate(
            {
                "version": "1.0",
                "domain": "sales",
                "datasource": "prod_doris",
                "entities": [
                    {
                        "name": "e",
                        "primary_key": "id",
                        "extra_entity_key": 123,
                    }
                ],
            }
        )


def test_datasource_yaml_config_validation() -> None:
    cfg = DataSourceYAMLConfig.model_validate(
        {
            "name": "prod_doris",
            "dialect": "doris",
            "host": "doris-fe.internal",
            "port": 9030,
            "database": "analytics",
            "username": "sl_readonly",
            "pool": {
                "min_size": 2,
                "max_size": 16,
                "query_timeout_seconds": 30,
                "connect_timeout_seconds": 5,
            },
            "ssl_mode": "verify_full",
        }
    )
    assert cfg.dialect == "doris"
    assert cfg.pool.max_size == 16
    assert cfg.ssl_mode == "verify_full"

    # Reject unsupported dialect
    with pytest.raises(ValidationError):
        DataSourceYAMLConfig.model_validate(
            {
                "name": "ds",
                "dialect": "oracle",
                "host": "localhost",
                "port": 1521,
                "database": "db",
                "username": "u",
            }
        )

    # Reject unsupported ssl_mode
    with pytest.raises(ValidationError):
        DataSourceYAMLConfig.model_validate(
            {
                "name": "ds",
                "dialect": "postgresql",
                "host": "localhost",
                "port": 5432,
                "database": "db",
                "username": "u",
                "ssl_mode": "allow",
            }
        )

    # Reject invalid pool (max_size < min_size)
    with pytest.raises(ValidationError):
        DataSourceYAMLConfig.model_validate(
            {
                "name": "ds",
                "dialect": "mysql",
                "host": "localhost",
                "port": 3306,
                "database": "db",
                "username": "u",
                "pool": {"min_size": 10, "max_size": 2},
            }
        )

    # Reject unknown extra field
    with pytest.raises(ValidationError):
        DataSourceYAMLConfig.model_validate(
            {
                "name": "ds",
                "dialect": "mysql",
                "host": "localhost",
                "port": 3306,
                "database": "db",
                "username": "u",
                "password": "secret",
            }
        )


def test_exploratory_policy_defaults_preserve_disabled_existing_bundles() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "measures": [
                        {"name": "amount", "column": "amount", "type": "decimal"}
                    ],
                }
            ],
        }
    )

    assert bundle.exploratory_queries.enabled is False
    assert bundle.exploratory_queries.allowed_roles == []
    assert bundle.entities[0].exploratory.enabled is False
    assert bundle.entities[0].exploratory.mandatory_filters == []
    assert bundle.entities[0].measures[0].allow_exploratory is False


def test_exploratory_policy_parses_enabled_domain_entity_and_measure() -> None:
    bundle = DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "analytics",
            "exploratory_queries": {
                "enabled": True,
                "allowed_roles": ["analyst"],
                "max_range_days": 31,
                "max_aggregations": 4,
            },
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
                        {
                            "name": "amount",
                            "column": "amount",
                            "type": "decimal",
                            "allow_exploratory": True,
                        }
                    ],
                }
            ],
        }
    )

    assert bundle.exploratory_queries.max_range_days == 31
    assert bundle.entities[0].exploratory.mandatory_filters[0].field == "is_test"
    assert bundle.entities[0].measures[0].allow_exploratory is True


@pytest.mark.parametrize("field", ["max_range_days", "max_aggregations", "max_dimensions", "max_filters", "max_aggregation_filters", "max_having", "max_join_depth", "max_limit"])
def test_exploratory_policy_rejects_non_positive_limits(field: str) -> None:
    with pytest.raises(ValidationError):
        DomainBundle.model_validate(
            {
                "version": "1.0",
                "domain": "sales",
                "datasource": "analytics",
                "exploratory_queries": {field: 0},
            }
        )
