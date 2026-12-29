from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import pytest

import semantic_layer.service.agent_service as agent_service_module
from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle
from semantic_layer.execution.executor import AsyncSQLAdapter
from semantic_layer.retrieval.enum_lookup import WarehouseAdapterResolver
from semantic_layer.service.agent_service import (
    AgentServiceError,
    AgentToolService,
    AuditEvent,
    AuditSink,
)
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot


@dataclass
class _Store:
    snapshot: DomainSnapshot

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return [self.snapshot]

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.snapshot if domain == self.snapshot.domain else None

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {self.snapshot.domain: self.snapshot.version_id}


class _Adapter:
    def __init__(
        self, rows: list[dict[str, Any]] | None = None, error: Exception | None = None
    ) -> None:
        self.rows = rows or []
        self.error = error
        self.calls: list[tuple[str, Sequence[Any]]] = []

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        self.calls.append((sql, params))
        if self.error is not None:
            raise self.error
        return self.rows


class _Resolver(WarehouseAdapterResolver):
    def __init__(self, adapter: AsyncSQLAdapter) -> None:
        self.adapter = adapter
        self.calls: list[str] = []

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]:
        self.calls.append(datasource)
        return self.adapter, "postgresql", ("SELECT",)


class _Audit(AuditSink):
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)


async def _service(adapter: _Adapter, audit: _Audit) -> AgentToolService:
    bundle = DomainBundle.model_validate(
        {
            "version": "1",
            "domain": "sales",
            "datasource": "analytics",
            "exploratory_queries": {"enabled": True, "allowed_roles": ["analyst"]},
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "id",
                    "physical_source": {"table": "fact_orders"},
                    "exploratory": {
                        "enabled": True,
                        "mandatory_filters": [
                            {
                                "name": "exclude_test",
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
                        }
                    ],
                    "dimensions": [
                        {"name": "region", "column": "region", "type": "string"},
                        {
                            "name": "is_test",
                            "column": "is_test",
                            "type": "boolean",
                            "hidden": True,
                        },
                    ],
                }
            ],
        }
    )
    ir = build_domain_ir(bundle, tenant_id="tenant-a")
    cache = DomainIRCache(
        store=_Store(
            DomainSnapshot(
                domain="sales",
                version_id="00000000-0000-0000-0000-000000000001",
                compiled_ir=ir.to_dict(),
                tenant_id="tenant-a",
            )
        ),
        listen_dsn=None,
    )
    await cache.warm_up()
    return AgentToolService(
        ir_cache=cache, adapter_resolver=_Resolver(adapter), audit_sink=audit
    )


def _caller(
    *, can_view_compiled_sql: bool = True, can_execute_exploratory_query: bool = True
) -> CallerContext:
    return CallerContext(
        tenant_id="tenant-a",
        user_id="user-a",
        roles=("analyst",),
        can_execute_exploratory_query=can_execute_exploratory_query,
        can_view_compiled_sql=can_view_compiled_sql,
        trace_id="tr_exploratory",
    )


def _request(*, dry_run: bool = False) -> dict[str, Any]:
    return {
        "domain": "sales",
        "root_entity": "orders",
        "purpose": {
            "user_question": "How much by region?",
            "reason": "No governed metric exists",
            "considered_metrics": [],
        },
        "aggregations": [
            {"function": "sum", "field": "orders.amount", "alias": "total"}
        ],
        "dimensions": ["orders.region"],
        "limit": 10,
        "dry_run": dry_run,
    }


@pytest.mark.asyncio
async def test_executes_unverified_query_and_emits_one_sanitized_audit_event() -> None:
    adapter, audit = _Adapter([{"region": "west", "total": 125}]), _Audit()
    service = await _service(adapter, audit)

    response = await service.execute_exploratory_query(
        _request(), _caller(can_view_compiled_sql=False)
    )

    assert response.governance_status == "unverified"
    assert response.rows == [{"region": "west", "total": 125}]
    assert response.normalized_query.root_entity == "orders"
    assert response.normalized_query.aggregations == [
        {"function": "sum", "field": "orders.amount", "alias": "total", "filters": []}
    ]
    assert response.lineage_summary.mandatory_filter_policies == ["exclude_test"]
    assert response.lineage_summary.compiled_sql is None
    assert len(audit.events) == 1
    assert audit.events[0].status == "success"
    assert audit.events[0].tool_name == "execute_exploratory_query"
    assert audit.events[0].compiled_sql is not None
    assert "%s" in audit.events[0].compiled_sql
    assert audit.events[0].request_fingerprint is not None


@pytest.mark.asyncio
async def test_dry_run_compiles_without_warehouse_execution() -> None:
    adapter, audit = _Adapter(), _Audit()
    service = await _service(adapter, audit)

    response = await service.execute_exploratory_query(
        _request(dry_run=True), _caller()
    )

    assert response.dry_run is True
    assert response.rows == []
    assert response.row_count == 0
    assert adapter.calls == []
    assert len(audit.events) == 1


@pytest.mark.asyncio
async def test_exploratory_compile_records_domain_and_dialect_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: list[tuple[str, str, float]] = []

    class _Histogram:
        def labels(self, *, domain: str, dialect: str) -> _Histogram:
            self.domain = domain
            self.dialect = dialect
            return self

        def observe(self, value: float) -> None:
            observations.append((self.domain, self.dialect, value))

    monkeypatch.setattr(agent_service_module, "COMPILE_DURATION_SECONDS", _Histogram())
    adapter, audit = _Adapter(), _Audit()
    service = await _service(adapter, audit)

    await service.execute_exploratory_query(_request(dry_run=True), _caller())

    assert observations and observations[0][:2] == ("sales", "postgresql")
    assert observations[0][2] >= 0


@pytest.mark.asyncio
async def test_invalid_raw_payload_is_audited_once_without_sensitive_content() -> None:
    adapter, audit = _Adapter(), _Audit()
    service = await _service(adapter, audit)
    payload = {"domain": "sales", "password": "leak-me", "sql": "SELECT * FROM secrets"}

    with pytest.raises(AgentServiceError) as raised:
        await service.execute_exploratory_query(payload, _caller())

    assert raised.value.error_code == "INVALID_EXPLORATORY_DSL"
    assert len(audit.events) == 1
    event = audit.events[0]
    assert event.status == "validation_error"
    assert "password" not in event.request_payload
    assert "sql" not in event.request_payload


@pytest.mark.asyncio
async def test_guardrail_failure_is_audited_once_as_blocked() -> None:
    adapter, audit = _Adapter(), _Audit()
    service = await _service(adapter, audit)

    with pytest.raises(AgentServiceError) as raised:
        await service.execute_exploratory_query(
            _request(), _caller(can_execute_exploratory_query=False)
        )

    assert raised.value.error_code == "EXPLORATORY_CAPABILITY_REQUIRED"
    assert len(audit.events) == 1
    assert audit.events[0].status == "blocked"


@pytest.mark.asyncio
async def test_equivalent_shape_with_different_values_shares_a_value_free_audit_fingerprint() -> None:
    first_audit, second_audit = _Audit(), _Audit()
    first = await _service(_Adapter(), first_audit)
    second = await _service(_Adapter(), second_audit)
    payload = _request(dry_run=True)
    different_values = dict(reversed(list(payload.items())))
    different_values["purpose"] = {
        **payload["purpose"],
        "user_question": "What was the revenue by region yesterday?",
        "reason": "A different analyst request",
    }

    await first.execute_exploratory_query(payload, _caller())
    await second.execute_exploratory_query(different_values, _caller())

    assert (
        first_audit.events[0].request_fingerprint
        == second_audit.events[0].request_fingerprint
    )

    adapter, audit = _Adapter(error=RuntimeError("connection unavailable")), _Audit()
    service = await _service(adapter, audit)

    with pytest.raises(AgentServiceError) as raised:
        await service.execute_exploratory_query(_request(), _caller())

    assert raised.value.error_code == "WAREHOUSE_EXECUTION_ERROR"
    assert len(audit.events) == 1
    assert audit.events[0].status == "db_error"


@pytest.mark.asyncio
async def test_authorization_runs_before_adapter_resolution_and_fingerprints_differ_by_semantics() -> None:
    adapter, audit = _Adapter(), _Audit()
    resolver = _Resolver(adapter)
    bundle = DomainBundle.model_validate(
        {
            "version": "1",
            "domain": "sales",
            "datasource": "analytics",
            "exploratory_queries": {"enabled": True, "allowed_roles": ["analyst"]},
            "entities": [
                {
                    "name": "orders",
                    "primary_key": "id",
                    "physical_source": {"table": "fact_orders"},
                    "exploratory": {"enabled": True},
                    "measures": [
                        {"name": "amount", "column": "amount", "type": "decimal", "allow_exploratory": True},
                        {"name": "discount", "column": "discount", "type": "decimal", "allow_exploratory": True},
                    ],
                    "dimensions": [{"name": "region", "column": "region", "type": "string"}],
                }
            ],
        }
    )
    ir = build_domain_ir(bundle, tenant_id="tenant-a")
    cache = DomainIRCache(
        store=_Store(
            DomainSnapshot(
                domain="sales",
                version_id="00000000-0000-0000-0000-000000000002",
                compiled_ir=ir.to_dict(),
                tenant_id="tenant-a",
            )
        ),
        listen_dsn=None,
    )
    await cache.warm_up()
    service = AgentToolService(ir_cache=cache, adapter_resolver=resolver, audit_sink=audit)

    with pytest.raises(AgentServiceError) as raised:
        await service.execute_exploratory_query(
            _request(), _caller(can_execute_exploratory_query=False)
        )
    assert raised.value.error_code == "EXPLORATORY_CAPABILITY_REQUIRED"
    assert resolver.calls == []

    first_req = _request(dry_run=True)
    second_req = _request(dry_run=True)
    second_req["aggregations"] = [
        {"function": "min", "field": "orders.discount", "alias": "total"}
    ]
    await service.execute_exploratory_query(first_req, _caller())
    await service.execute_exploratory_query(second_req, _caller())
    assert audit.events[-2].request_fingerprint != audit.events[-1].request_fingerprint


@pytest.mark.asyncio
async def test_non_mapping_and_invalid_json_body_are_audited_with_clear_error() -> None:
    audit = _Audit()
    service = await _service(_Adapter(), audit)

    with pytest.raises(AgentServiceError) as non_obj:
        await service.execute_exploratory_query(["not", "an", "object"], _caller())
    assert non_obj.value.error_code == "INVALID_EXPLORATORY_DSL"
    assert "JSON object" in non_obj.value.error.message

    with pytest.raises(AgentServiceError) as bad_json:
        await service.execute_exploratory_query(
            None, _caller(), body_error="Request body must be valid JSON."
        )
    assert bad_json.value.error_code == "INVALID_EXPLORATORY_DSL"
    assert "valid JSON" in bad_json.value.error.message
    assert len(audit.events) == 2
