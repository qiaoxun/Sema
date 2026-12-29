from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from semantic_layer.auth.cls import evaluate_cls_access, mask_value
from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.domain.dsl_schema import DSLValidationError, SemanticQueryDSL
from semantic_layer.domain.dsl_validator import DSLValidator
from semantic_layer.domain.exploratory_dsl import ExploratoryQueryDSL
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.promoter import synthesize_promotion
from semantic_layer.domain.yaml_schema import CLSPolicyDef, DomainBundle
from semantic_layer.execution.formatter import ResultFormatter
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.models import (
    ExplainQueryLineageRequest,
    GetModelDetailsRequest,
)
from semantic_layer.service.agent_service import (
    AgentServiceError,
    AgentToolService,
    _semantic_exploratory_fingerprint,
)
from semantic_layer.storage.audit import AuditLogEntry
from semantic_layer.storage.crawler import CrawledColumnSpec, StoredTableSnapshot
from semantic_layer.storage.drift import build_drift_report
from semantic_layer.storage.ir_cache import DomainSnapshot


def _caller(
    *,
    tenant_id: str = "tenant-a",
    roles: tuple[str, ...] = ("analyst",),
    can_view_compiled_sql: bool = True,
) -> CallerContext:
    return CallerContext(
        tenant_id=tenant_id,
        user_id="user-1",
        roles=roles,
        org_scopes=("org-1",),
        trace_id="tr_feat",
        can_view_compiled_sql=can_view_compiled_sql,
    )


def _sales_bundle() -> DomainBundle:
    return DomainBundle.model_validate(
        {
            "version": "1.0",
            "domain": "sales",
            "datasource": "pg_sales",
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "order_id",
                    "physical_source": {
                        "table": "public.orders",
                        "partition": {
                            "column": "order_date",
                            "dimension": "order_date",
                            "physical_format": "date",
                            "require_filter": False,
                        },
                    },
                    "measures": [
                        {"name": "amount", "column": "total_amount", "type": "decimal"}
                    ],
                    "dimensions": [
                        {"name": "order_date", "column": "order_date", "type": "date"},
                        {"name": "region", "column": "region", "type": "string"},
                        {
                            "name": "customer_phone",
                            "column": "mobile",
                            "type": "string",
                            "sensitivity": "pii_mask",
                            "cls_policy": {
                                "mask_strategy": "phone",
                                "allowed_roles": ["pii_viewer"],
                                "allow_filter": False,
                                "allow_group_by": True,
                            },
                        },
                        {
                            "name": "ssn",
                            "column": "ssn",
                            "type": "string",
                            "sensitivity": "restricted",
                            "cls_policy": {
                                "allowed_roles": ["compliance"],
                            },
                        },
                    ],
                }
            ],
            "metrics": [
                {
                    "name": "gmv",
                    "type": "atomic",
                    "entity": "orders",
                    "expression": "SUM(amount)",
                },
                {
                    "name": "double_gmv",
                    "type": "composite",
                    "expression": "gmv * 2",
                },
            ],
        }
    )


# ---------------------------------------------------------------------------
# 1. explain_query_lineage
# ---------------------------------------------------------------------------


class _FakeAuditQueryStore:
    def __init__(self, entries: dict[str, AuditLogEntry]) -> None:
        self._entries = entries

    async def get_by_query_id(
        self,
        query_id: str,
        *,
        caller: CallerContext,
        is_platform_admin: bool = False,
        include_compiled_sql: bool = True,
    ) -> AuditLogEntry | None:
        entry = self._entries.get(query_id)
        if entry is None:
            return None
        if not is_platform_admin and entry.tenant_id != caller.tenant_id:
            return None
        if not include_compiled_sql:
            return entry.model_copy(update={"compiled_sql": None})
        return entry


class _FakeIRCache:
    def __init__(self, domains: dict[str, Any]) -> None:
        self._snaps = {
            name: DomainSnapshot(
                domain=name,
                version_id=str(uuid4()),
                compiled_ir=ir.to_dict(),
                tenant_id=ir.tenant_id or "tenant-a",
            )
            for name, ir in domains.items()
        }

    def snapshots(self) -> dict[str, DomainSnapshot]:
        return dict(self._snaps)

    def get(self, domain: str) -> DomainSnapshot | None:
        return self._snaps.get(domain)


@pytest.mark.asyncio
async def test_explain_query_lineage_returns_tables_and_respects_sql_redaction() -> None:
    bundle = _sales_bundle()
    ir = build_domain_ir(bundle, tenant_id="tenant-a")
    cache = _FakeIRCache({"sales": ir})
    entry = AuditLogEntry(
        query_id="qry_abc",
        trace_id="tr_orig",
        tenant_id="tenant-a",
        user_id="user-1",
        tool_name="execute_semantic_query",
        domain_name="sales",
        datasource_name="pg_sales",
        request_dsl={"domain": "sales", "metrics": ["gmv"]},
        compiled_sql='WITH cte AS (SELECT total_amount FROM "public"."orders") SELECT SUM(total_amount) FROM cte',
        lineage_json={
            "governance_status": "verified",
            "dialect": "postgresql",
            "metric_definitions": {"gmv": "SUM(amount)"},
            "applied_filters": ["orders.region = 'EAST'"],
            "masked_columns": ["orders.customer_phone"],
        },
        status="success",
        compile_ms=3,
        exec_ms=12,
        row_count=5,
        is_truncated=False,
        created_at=datetime.now(UTC),
    )
    service = AgentToolService(
        ir_cache=cache,
        audit_query_store=_FakeAuditQueryStore({"qry_abc": entry}),
    )

    resp = await service.explain_query_lineage(
        ExplainQueryLineageRequest(query_id="qry_abc"),
        _caller(can_view_compiled_sql=True),
    )
    assert resp.status == "ok"
    assert resp.trace_id == "tr_orig"
    assert resp.lineage["physical_tables"] == ["public.orders"]
    assert resp.lineage["metric_definitions"] == {"gmv": "SUM(amount)"}
    assert resp.lineage["masked_columns"] == ["orders.customer_phone"]
    assert resp.lineage["compiled_sql"] is not None

    hidden_resp = await service.explain_query_lineage(
        ExplainQueryLineageRequest(query_id="qry_abc"),
        _caller(can_view_compiled_sql=False),
    )
    assert hidden_resp.lineage["compiled_sql"] is None

    # Cross-tenant lookup returns 404 QUERY_NOT_FOUND.
    with pytest.raises(AgentServiceError) as exc_info:
        await service.explain_query_lineage(
            ExplainQueryLineageRequest(query_id="qry_abc"),
            _caller(tenant_id="tenant-other"),
        )
    assert exc_info.value.http_status == 404
    assert exc_info.value.error_code == "QUERY_NOT_FOUND"


# ---------------------------------------------------------------------------
# 2. Schema drift detection
# ---------------------------------------------------------------------------


def test_schema_drift_detects_missing_type_partition_and_new_columns() -> None:
    bundle = _sales_bundle()
    ir_dict = build_domain_ir(bundle, tenant_id="tenant-a").to_dict()
    snapshot = StoredTableSnapshot(
        schema_name="public",
        table_name="orders",
        table_comment="Orders table",
        columns_json=[
            CrawledColumnSpec(name="order_id", type="bigint", nullable=False, is_pk=True),
            CrawledColumnSpec(name="order_date", type="date", nullable=False),
            CrawledColumnSpec(name="total_amount", type="varchar(64)", nullable=True),
            CrawledColumnSpec(name="mobile", type="text", nullable=True),
            CrawledColumnSpec(name="ssn", type="text", nullable=True),
            CrawledColumnSpec(name="promo_code", type="varchar(32)", nullable=True),
        ],
        partition_info={"columns": ["created_date"]},
        crawled_at=datetime.now(UTC),
    )

    report = build_drift_report({"sales": ir_dict}, [snapshot])
    kinds = {(f.kind, f.column) for f in report.findings}
    assert ("COLUMN_MISSING", "region") in kinds
    assert ("TYPE_CHANGED", "total_amount") in kinds
    assert ("PARTITION_CHANGED", "order_date") in kinds
    assert ("NEW_COLUMN", "promo_code") in kinds

    type_finding = next(f for f in report.findings if f.kind == "TYPE_CHANGED")
    assert "metric:gmv" in type_finding.impacted_assets
    assert "metric:double_gmv" in type_finding.impacted_assets
    assert report.breaking_count == 2
    assert report.warning_count == 1
    assert report.info_count == 1


# ---------------------------------------------------------------------------
# 3. Exploratory fingerprint & promotion synthesizer
# ---------------------------------------------------------------------------


def test_semantic_exploratory_fingerprint_ignores_literal_values() -> None:
    dsl_a = ExploratoryQueryDSL.model_validate(
        {
            "purpose": {
                "user_question": "Revenue by region",
                "reason": "Ad hoc check",
                "considered_metrics": [],
            },
            "domain": "sales",
            "root_entity": "orders",
            "aggregations": [{"alias": "total_amt", "function": "sum", "field": "orders.amount"}],
            "dimensions": ["orders.region"],
            "filters": [{"field": "orders.region", "operator": "eq", "value": "EAST"}],
        }
    )
    dsl_b = ExploratoryQueryDSL.model_validate(
        {
            "purpose": {
                "user_question": "Revenue for west",
                "reason": "Compare regions",
                "considered_metrics": [],
            },
            "domain": "sales",
            "root_entity": "orders",
            "aggregations": [{"alias": "total_amt", "function": "sum", "field": "orders.amount"}],
            "dimensions": ["orders.region"],
            "filters": [{"field": "orders.region", "operator": "eq", "value": "WEST"}],
        }
    )
    assert _semantic_exploratory_fingerprint(dsl_a) == _semantic_exploratory_fingerprint(dsl_b)


def test_synthesize_promotion_builds_valid_metric_and_verified_query() -> None:
    base_yaml = """version: "1.0"
domain: sales
datasource: pg_sales
entities:
  - name: orders
    primary_key: order_id
    physical_source:
      table: public.orders
    measures:
      - name: amount
        column: total_amount
        type: decimal
    dimensions:
      - name: order_id
        column: order_id
        type: string
      - name: region
        column: region
        type: string
      - name: status
        column: status
        type: string
metrics: []
"""
    preview = synthesize_promotion(
        domain="sales",
        existing_files={"sales.yaml": base_yaml},
        sample_dsl={
            "root_entity": "orders",
            "aggregations": [
                {
                    "function": "sum",
                    "field": "amount",
                    "filters": [{"field": "status", "operator": "eq", "value": "paid"}],
                }
            ],
            "dimensions": ["orders.region"],
        },
        metric_name="paid_gmv",
        display_name="Paid GMV",
    )
    assert preview.metric_name == "paid_gmv"
    assert preview.metric_definition["type"] == "derived"
    assert preview.metric_definition["filters"] == ["status = 'paid'"]
    assert preview.verified_query_definition is not None
    assert preview.validation["valid"] is True


# ---------------------------------------------------------------------------
# 4. CLS & PII Masking
# ---------------------------------------------------------------------------


def test_cls_masking_helpers() -> None:
    assert mask_value("13800138000", "phone") == "138****8000"
    assert mask_value("alice@example.com", "email") == "a***@example.com"
    assert mask_value("1234567890", "last4") == "******7890"
    assert mask_value("secret", "redact") == "[REDACTED]"
    assert mask_value("secret", "hash").startswith("sha256:")
    assert mask_value("110101199001011234", "id_card") == "110***********1234"

    policy = CLSPolicyDef(mask_strategy="phone", allowed_roles=["pii_viewer"])
    assert evaluate_cls_access(_caller(roles=("analyst",)), cls_policy=policy) == ("mask", "phone")
    assert evaluate_cls_access(_caller(roles=("pii_viewer",)), cls_policy=policy) == ("allow_raw", None)


@pytest.mark.asyncio
async def test_cls_enforced_across_discovery_validation_and_formatter() -> None:
    bundle = _sales_bundle()
    ir = build_domain_ir(bundle, tenant_id="tenant-a")
    cache = _FakeIRCache({"sales": ir})
    details_svc = ModelDetailsService(cache)

    # Analyst sees customer_phone as masked and does NOT see restricted ssn.
    analyst_details = await details_svc.get_details(
        GetModelDetailsRequest(domain="sales", entity_names=["orders"]),
        _caller(roles=("analyst",)),
    )
    dim_map = {d.name: d for d in analyst_details.entities[0].dimensions}
    assert "ssn" not in dim_map
    assert dim_map["customer_phone"].masked is True
    assert dim_map["customer_phone"].mask_strategy == "phone"

    # Compliance role sees ssn unmasked.
    comp_details = await details_svc.get_details(
        GetModelDetailsRequest(domain="sales", entity_names=["orders"]),
        _caller(roles=("compliance",)),
    )
    assert "ssn" in {d.name for d in comp_details.entities[0].dimensions}

    # Filtering on masked column is blocked to prevent inference attacks.
    with pytest.raises(DSLValidationError) as exc_filter:
        DSLValidator.validate(
            SemanticQueryDSL(
                domain="sales",
                metrics=["gmv"],
                filters=[
                    {"field": "orders.customer_phone", "operator": "like", "value": "138%"}
                ],
            ),
            ir,
            caller=_caller(roles=("analyst",)),
        )
    assert exc_filter.value.error.error_code == "CLS_FILTER_DENIED"

    # Restricted column raises FIELD_ACCESS_DENIED.
    with pytest.raises(DSLValidationError) as exc_deny:
        DSLValidator.validate(
            SemanticQueryDSL(
                domain="sales",
                metrics=["gmv"],
                dimensions=["orders.ssn"],
            ),
            ir,
            caller=_caller(roles=("analyst",)),
        )
    assert exc_deny.value.error.error_code == "FIELD_ACCESS_DENIED"

    # Compiler attaches mask_strategy and ResultFormatter masks output deterministically.
    compiled = CompilerPipeline().compile(
        SemanticQueryDSL(
            domain="sales",
            metrics=["gmv"],
            dimensions=["orders.customer_phone"],
        ),
        ir,
        "postgresql",
        _caller(roles=("analyst",)),
    )
    assert compiled.masked_columns == ["orders.customer_phone"]
    col_masks = {c.name: c.mask_strategy for c in compiled.columns if c.mask_strategy}
    formatted = ResultFormatter(100).format(
        [{"orders.customer_phone": "13800138000", "gmv": 99}],
        mask_strategies=col_masks,
    )
    assert formatted["rows"][0]["orders.customer_phone"] == "138****8000"
