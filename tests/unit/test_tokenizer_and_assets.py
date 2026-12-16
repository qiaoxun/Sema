from __future__ import annotations

import json

from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle
from semantic_layer.retrieval.assets import SemanticAssetCard, build_asset_cards
from semantic_layer.retrieval.tokenizer import (
    tokenize_query,
    tokenize_text,
    tokenize_to_list,
)


def _make_sample_bundle() -> DomainBundle:
    return DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales_analytics",
            "display_name": "销售分析域",
            "datasource": "prod_doris",
            "timezone": "Asia/Shanghai",
            "allowed_tenants": ["tenant-a"],
            "entities": [
                {
                    "name": "sales_order",
                    "display_name": "销售订单",
                    "description": "平台交易订单主表",
                    "physical_source": {
                        "table": "dwd.secret_fact_sales_order",
                    },
                    "primary_key": "order_id",
                    "default_time_dimension": "order_date",
                    "caveats": ["统计销售额时应排除测试订单"],
                    "rls_policies": [
                        {
                            "name": "tenant_iso_secret",
                            "column": "rls_tenant_col",
                            "context_key": "tenant_id",
                            "operator": "eq",
                            "bypass_roles": ["super_secret_bypass_role"],
                        }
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
                        {
                            "name": "order_date",
                            "column": "dt",
                            "type": "date",
                            "description": "下单日期",
                        },
                        {
                            "name": "is_test",
                            "column": "secret_is_test_col",
                            "type": "integer",
                            "description": "内部测试标记字段",
                            "hidden": True,
                            "enum_mapping": {"1": ["内部测试订单"]},
                        },
                        {
                            "name": "region",
                            "column": "region_code",
                            "type": "string",
                            "description": "销售大区",
                            "enum_mapping": {"EAST_CHINA": ["华东", "华东区"]},
                        },
                    ],
                },
                {
                    "name": "active_customer_view",
                    "display_name": "活跃客户",
                    "primary_key": "customer_id",
                    "physical_source": {
                        "virtual_view": "SELECT customer_id FROM dwd.private_dim_customer WHERE secret_flag = 0",
                    },
                    "dimensions": [
                        {
                            "name": "industry",
                            "column": "industry",
                            "type": "string",
                            "description": "客户行业",
                        }
                    ],
                },
            ],
            "metrics": [
                {
                    "name": "valid_gmv",
                    "display_name": "有效成交额",
                    "type": "derived",
                    "entity": "sales_order",
                    "base_expression": "SUM(sales_order.total_amount)",
                    "filters": ["sales_order.is_test = 0"],
                    "unit": "CNY",
                    "description": "剔除测试单后的订单金额",
                },
                {
                    "name": "aov",
                    "display_name": "客单价",
                    "type": "derived",
                    "base_metric": "valid_gmv",
                    "unit": "CNY",
                    "description": "平均每单金额",
                },
            ],
            "glossary": [
                {
                    "term": "GMV",
                    "synonyms": ["成交额", "交易总额", "有效销售额"],
                    "mapped_metrics": ["valid_gmv"],
                    "definition": "平台有效交易总金额",
                }
            ],
            "verified_queries": [
                {
                    "id": "vq_east_china_gmv",
                    "question": "华东区各行业有效成交额是多少？",
                    "dsl": {
                        "domain": "sales_analytics",
                        "metrics": ["valid_gmv"],
                        "dimensions": ["active_customer_view.industry"],
                        "time_dimension": {
                            "dimension": "sales_order.order_date",
                            "granularity": "month",
                        },
                    },
                }
            ],
        }
    )


def test_tokenize_text_splits_identifiers_camelcase_and_chinese() -> None:
    result = tokenize_text("valid_gmv SalesOrder.totalAmount 有效成交额")
    assert result == "valid gmv sales order total amount 有效 成交 成交额 有效成交额"


def test_tokenize_to_list_deduplicates_preserving_deterministic_order() -> None:
    tokens = tokenize_to_list("valid_gmv validGmv SalesOrder.SalesOrder 有效成交额 有效")
    assert tokens == [
        "valid",
        "gmv",
        "sales",
        "order",
        "有效",
        "成交",
        "成交额",
        "有效成交额",
    ]


def test_tokenize_query_handles_empty_and_punctuation_gracefully() -> None:
    assert tokenize_query("") == ""
    assert tokenize_query("   ") == ""
    assert tokenize_query("...___---!@#$%^&*()  ") == ""
    assert tokenize_to_list("...") == []


def test_build_asset_cards_covers_all_four_asset_types() -> None:
    bundle = _make_sample_bundle()
    domain_ir = build_domain_ir(bundle)

    cards = build_asset_cards(bundle, domain_ir)
    assert all(isinstance(card, SemanticAssetCard) for card in cards)

    by_type = {}
    for card in cards:
        by_type.setdefault(card.asset_type, []).append(card)

    assert set(by_type.keys()) == {"entity", "metric", "glossary", "verified_query"}
    assert [c.asset_name for c in by_type["entity"]] == ["sales_order", "active_customer_view"]
    assert [c.asset_name for c in by_type["metric"]] == ["valid_gmv", "aov"]
    assert [c.asset_name for c in by_type["glossary"]] == ["GMV"]
    assert [c.asset_name for c in by_type["verified_query"]] == ["vq_east_china_gmv"]

    # Deterministic output when domain_ir is omitted or passed repeatedly.
    assert build_asset_cards(bundle) == cards


def test_entity_card_excludes_hidden_dimensions_and_sensitive_internals() -> None:
    bundle = _make_sample_bundle()
    cards = build_asset_cards(bundle)
    entity_cards = {c.asset_name: c for c in cards if c.asset_type == "entity"}

    sales_card = entity_cards["sales_order"]
    assert sales_card.domain == "sales_analytics"
    assert sales_card.metadata_json["name"] == "sales_order"
    assert sales_card.metadata_json["display_name"] == "销售订单"
    assert sales_card.metadata_json["description"] == "平台交易订单主表"
    assert sales_card.metadata_json["caveats"] == ["统计销售额时应排除测试订单"]

    dim_names = [d["name"] for d in sales_card.metadata_json["dimensions"]]
    assert "order_date" in dim_names
    assert "region" in dim_names
    assert "is_test" not in dim_names

    serialized = json.dumps(sales_card.model_dump(), ensure_ascii=False)
    for forbidden in (
        "is_test",
        "secret_is_test_col",
        "内部测试标记字段",
        "内部测试订单",
        "rls_policies",
        "tenant_iso_secret",
        "rls_tenant_col",
        "super_secret_bypass_role",
        "dwd.secret_fact_sales_order",
    ):
        assert forbidden not in serialized

    assert "华东区" in sales_card.search_text
    assert "华东" in sales_card.tokenized_text

    view_card = entity_cards["active_customer_view"]
    view_serialized = json.dumps(view_card.model_dump(), ensure_ascii=False)
    assert "private_dim_customer" not in view_serialized
    assert "secret_flag" not in view_serialized
    assert "virtual_view" not in view_serialized


def test_metric_glossary_and_verified_query_cards_content() -> None:
    bundle = _make_sample_bundle()
    cards = build_asset_cards(bundle)

    metric_cards = {c.asset_name: c for c in cards if c.asset_type == "metric"}
    gmv_card = metric_cards["valid_gmv"]
    assert gmv_card.metadata_json["name"] == "valid_gmv"
    assert gmv_card.metadata_json["display_name"] == "有效成交额"
    assert gmv_card.metadata_json["type"] == "derived"
    assert gmv_card.metadata_json["entity"] == "sales_order"
    assert gmv_card.metadata_json["unit"] == "CNY"
    assert gmv_card.metadata_json["synonyms"] == ["成交额", "交易总额", "有效销售额"]
    assert "成交额" in gmv_card.search_text
    assert "有效成交额" in gmv_card.tokenized_text
    assert "SUM(" not in json.dumps(gmv_card.model_dump(), ensure_ascii=False)

    aov_card = metric_cards["aov"]
    assert aov_card.metadata_json["base_metric"] == "valid_gmv"
    assert aov_card.metadata_json["synonyms"] == []

    glossary_card = next(c for c in cards if c.asset_type == "glossary")
    assert glossary_card.metadata_json == {
        "term": "GMV",
        "synonyms": ["成交额", "交易总额", "有效销售额"],
        "definition": "平台有效交易总金额",
        "mapped_metrics": ["valid_gmv"],
    }
    assert "gmv" in glossary_card.tokenized_text

    vq_card = next(c for c in cards if c.asset_type == "verified_query")
    assert vq_card.asset_name == "vq_east_china_gmv"
    assert vq_card.metadata_json["id"] == "vq_east_china_gmv"
    assert vq_card.metadata_json["question"] == "华东区各行业有效成交额是多少？"
    assert vq_card.metadata_json["metrics"] == ["valid_gmv"]
    assert vq_card.metadata_json["dimensions"] == ["active_customer_view.industry"]
    assert vq_card.metadata_json["dsl"]["metrics"] == ["valid_gmv"]
    assert "有效" in vq_card.tokenized_text
