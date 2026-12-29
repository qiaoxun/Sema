from __future__ import annotations

import json
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.server.fastmcp.exceptions import ToolError

import semantic_layer.main as main_module
from semantic_layer.auth.context import CallerContext
from semantic_layer.compiler.dialect import DialectName
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.compute import ComputeExecutor
from semantic_layer.config import Settings
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import (
    DimensionDef,
    DomainBundle,
    EntityDef,
    EntityExploratoryPolicy,
    ExploratoryQueryPolicy,
    MeasureDef,
    MetricDef,
    PartitionConfig,
    PhysicalSource,
    RLSPolicy,
)
from semantic_layer.execution.executor import (
    AsyncSQLAdapter,
    QueryExecutor,
    QueryTimeoutError,
)
from semantic_layer.mcp_stdio import StdioConfig, create_stdio_mcp_server
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.retrieval.search import (
    HybridSearchService,
    SemanticAssetCandidate,
    SemanticAssetStore,
)
from semantic_layer.service import AgentServiceError, AgentToolService
from semantic_layer.service.agent_service import AuditEvent, AuditSink
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot

JWT_SECRET = "p" * 32
FORBIDDEN_AUTH_FIELDS = {"tenant_id", "user_id", "roles", "org_scopes"}
TOOL_NAMES = (
    "search_semantic_assets",
    "get_model_details",
    "lookup_dimension_values",
    "execute_semantic_query",
    "execute_exploratory_query",
    "explain_query_lineage",
)


def _settings() -> Settings:
    return Settings(
        meta_db_dsn="postgresql://unused",
        master_key="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        jwt_secret=JWT_SECRET,
        mcp_allowed_hosts=["test", "test:*"],
        hide_sql_roles=("no_sql",),
        exploratory_query_roles=("analyst",),
    )


def _auth_header(
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "user-1",
    roles: list[str] | None = None,
    org_scopes: list[str] | None = None,
) -> dict[str, str]:
    claims: dict[str, Any] = {
        "tenant_id": tenant_id,
        "sub": user_id,
        "roles": roles if roles is not None else ["analyst"],
        "org_scopes": org_scopes if org_scopes is not None else ["org-east"],
        "exp": int(time.time()) + 300,
    }
    token = jwt.encode(claims, JWT_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@dataclass
class _FakeDomainStore:
    snapshots_map: dict[str, DomainSnapshot]

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return list(self.snapshots_map.values())

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.snapshots_map.get(domain)

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {k: v.version_id for k, v in self.snapshots_map.items()}


class _FakeAssetStore(SemanticAssetStore):
    def __init__(self, candidates: list[SemanticAssetCandidate]) -> None:
        self._candidates = candidates

    async def search_candidates(
        self,
        *,
        version_ids: Sequence[str],
        tokenized_query: str,
        raw_query: str,
        query_embedding: Sequence[float] | None,
        asset_types: Sequence[str],
        candidate_limit: int,
    ) -> list[SemanticAssetCandidate]:
        allowed_versions = set(version_ids)
        allowed_types = set(asset_types)
        return [
            item
            for item in self._candidates
            if item.version_id in allowed_versions and item.asset_type in allowed_types
        ][:candidate_limit]


class _FakeSQLAdapter(AsyncSQLAdapter):
    def __init__(self, rows: list[dict[str, Any]], *, fail_with: Exception | None = None) -> None:
        self._rows = rows
        self._fail_with = fail_with

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if self._fail_with is not None:
            raise self._fail_with
        return self._rows


class _FakeAdapterResolver(WarehouseAdapterResolver):
    def __init__(self, adapter: AsyncSQLAdapter, dialect: DialectName = "postgresql") -> None:
        self._adapter = adapter
        self._dialect = dialect

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]:
        return self._adapter, self._dialect, ("SELECT",)


def _sales_bundle() -> DomainBundle:
    return DomainBundle(
        version="1.0.0",
        domain="sales",
        display_name="Sales Analytics",
        datasource="warehouse_pg",
        timezone="UTC",
        exploratory_queries=ExploratoryQueryPolicy(enabled=True, allowed_roles=["analyst"]),
        entities=[
            EntityDef(
                name="sales_order",
                display_name="Sales Order",
                physical_source=PhysicalSource(
                    table="dwd.sales_order",
                    partition=PartitionConfig(
                        column="dt",
                        dimension="order_date",
                        physical_format="date",
                        require_filter=True,
                        max_range_days=90,
                    ),
                ),
                primary_key="id",
                default_time_dimension="order_date",
                exploratory=EntityExploratoryPolicy(enabled=True),
                rls_policies=[
                    RLSPolicy(
                        name="tenant_scope",
                        column="tenant_id",
                        context_key="tenant_id",
                        operator="eq",
                    ),
                ],
                dimensions=[
                    DimensionDef(
                        name="order_date",
                        column="dt",
                        type="date",
                    ),
                    DimensionDef(
                        name="status",
                        column="status_code",
                        type="string",
                        allow_live_lookup=True,
                        enum_mapping={"PAID": ["paid", "completed"]},
                    ),
                    DimensionDef(
                        name="channel",
                        column="channel_code",
                        type="string",
                        allow_live_lookup=True,
                    ),
                ],
                measures=[
                    MeasureDef(
                        name="amount", column="amount", type="decimal", allow_exploratory=True
                    ),
                ],
            )
        ],
        metrics=[
            MetricDef(
                name="valid_gmv",
                display_name="Valid GMV",
                type="atomic",
                entity="sales_order",
                expression="SUM(sales_order.amount)",
                description="Total confirmed sales amount.",
            )
        ],
    )


def _restricted_bundle() -> DomainBundle:
    return DomainBundle(
        version="1.0.0",
        domain="restricted_hr",
        display_name="Restricted HR",
        datasource="warehouse_pg",
        entities=[
            EntityDef(
                name="employee",
                physical_source=PhysicalSource(table="hr.employee"),
                primary_key="id",
                dimensions=[DimensionDef(name="dept", column="dept", type="string")],
                measures=[MeasureDef(name="id", column="id", type="integer")],
            )
        ],
        metrics=[
            MetricDef(
                name="headcount",
                type="atomic",
                entity="employee",
                expression="COUNT(employee.id)",
            )
        ],
    )


class _RecordingAudit(AuditSink):
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    async def record(self, event: AuditEvent) -> None:
        self.events.append(event)


async def _build_service(
    *,
    adapter: AsyncSQLAdapter | None = None,
    rate_limiter: InMemoryRateLimiter | None = None,
    audit_sink: AuditSink | None = None,
) -> AgentToolService:
    sales_ir = build_domain_ir(_sales_bundle(), tenant_id="tenant-a")
    restricted_ir = build_domain_ir(_restricted_bundle(), tenant_id="tenant-other")
    snaps = {
        "sales": DomainSnapshot(
            domain="sales",
            version_id="00000000-0000-0000-0000-000000000001",
            compiled_ir=sales_ir.to_dict(),
            tenant_id="tenant-a",
        ),
        "restricted_hr": DomainSnapshot(
            domain="restricted_hr",
            version_id="00000000-0000-0000-0000-000000000002",
            compiled_ir=restricted_ir.to_dict(),
            tenant_id="tenant-other",
        ),
    }
    ir_cache = DomainIRCache(store=_FakeDomainStore(snaps), listen_dsn=None)
    await ir_cache.warm_up()

    candidates = [
        SemanticAssetCandidate(
            domain="sales",
            version_id="00000000-0000-0000-0000-000000000001",
            asset_type="metric",
            asset_name="valid_gmv",
            metadata_json={
                "display_name": "Valid GMV",
                "entity": "sales_order",
                "type": "atomic",
                "description": "Total confirmed sales amount.",
            },
            search_text="valid_gmv sales amount",
            bm25_rank=1,
            trgm_score=0.9,
        ),
        SemanticAssetCandidate(
            domain="restricted_hr",
            version_id="00000000-0000-0000-0000-000000000002",
            asset_type="metric",
            asset_name="headcount",
            metadata_json={"display_name": "Headcount", "entity": "employee", "type": "atomic"},
            search_text="headcount",
            bm25_rank=1,
            trgm_score=0.9,
        ),
    ]
    resolver = _FakeAdapterResolver(adapter or _FakeSQLAdapter([{"valid_gmv": 120.5}]))
    return AgentToolService(
        ir_cache=ir_cache,
        search_service=HybridSearchService(
            ir_cache=ir_cache,
            asset_store=_FakeAssetStore(candidates),
            embedding_client=None,
        ),
        model_details_service=ModelDetailsService(ir_cache),
        enum_lookup_service=EnumLookupService(
            ir_cache=ir_cache,
            rate_limiter=rate_limiter or InMemoryRateLimiter(),
            adapter_resolver=resolver,
        ),
        compiler_pipeline=CompilerPipeline(),
        compute_executor=ComputeExecutor(max_workers=2),
        query_executor=QueryExecutor(),
        adapter_resolver=resolver,
        audit_sink=audit_sink,
    )


def _collect_schema_property_names(
    schema: Any, components: dict[str, Any], seen_refs: set[str] | None = None
) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    seen = set() if seen_refs is None else seen_refs
    names: set[str] = set()
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        comp_name = ref.split("/")[-1]
        if comp_name not in seen:
            seen.add(comp_name)
            names.update(_collect_schema_property_names(components.get(comp_name, {}), components, seen))
    props = schema.get("properties")
    if isinstance(props, dict):
        names.update(props.keys())
        for sub_schema in props.values():
            names.update(_collect_schema_property_names(sub_schema, components, seen))
    for key in ("items", "additionalProperties"):
        if key in schema:
            names.update(_collect_schema_property_names(schema[key], components, seen))
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(key), list):
            for item in schema[key]:
                names.update(_collect_schema_property_names(item, components, seen))
    return names


def _parse_mcp_rpc_response(response: httpx.Response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        return response.json()
    for line in response.text.splitlines():
        if line.startswith("data:"):
            raw = line.split(":", 1)[1].strip()
            if raw:
                return json.loads(raw)
    raise AssertionError(f"Unable to parse MCP response: {response.text}")


def _extract_mcp_result_payload(rpc_body: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    result = rpc_body["result"]
    is_error = bool(result.get("isError", False))
    if not is_error and isinstance(result.get("structuredContent"), dict):
        return False, result["structuredContent"]
    text = result["content"][0]["text"]
    if text.startswith("Error executing tool "):
        _, text = text.split(": ", 1)
    return is_error, json.loads(text)

def _exploratory_dsl(*, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "domain": "sales",
        "root_entity": "sales_order",
        "purpose": {
            "user_question": "What is order value by status?",
            "reason": "No governed metric answers this breakdown.",
            "considered_metrics": ["valid_gmv"],
        },
        "aggregations": [
            {"function": "sum", "field": "sales_order.amount", "alias": "total_amount"}
        ],
        "dimensions": ["sales_order.status"],
        "time_dimension": {
            "name": "sales_order.order_date",
            "date_range": ["2026-01-01", "2026-01-07"],
        },
        "limit": 10,
    }
    if extra:
        payload.update(extra)
    return payload


@pytest.mark.asyncio
async def test_zero_auth_fields_in_openapi_and_mcp_schemas() -> None:
    service = await _build_service()
    app = main_module.create_app(settings=_settings(), agent_service=service)

    openapi = app.openapi()
    components = openapi.get("components", {}).get("schemas", {})
    for tool_name in TOOL_NAMES:
        path = f"/api/v1/agent/tools/{tool_name}"
        assert path in openapi["paths"], f"Missing REST path {path}"
        post_op = openapi["paths"][path]["post"]
        req_schema = post_op["requestBody"]["content"]["application/json"]["schema"]
        prop_names = _collect_schema_property_names(req_schema, components)
        assert FORBIDDEN_AUTH_FIELDS.isdisjoint(prop_names), (
            f"REST {path} leaked auth properties: {FORBIDDEN_AUTH_FIELDS & prop_names}"
        )

    async with app.router.lifespan_context(app) if False else _mcp_client(app) as client:
        resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream", **_auth_header()},
        )
    assert resp.status_code == 200
    tools = _parse_mcp_rpc_response(resp)["result"]["tools"]
    by_name = {tool["name"]: tool for tool in tools}
    assert set(TOOL_NAMES).issubset(by_name.keys())
    for tool_name in TOOL_NAMES:
        props = set(by_name[tool_name]["inputSchema"].get("properties", {}).keys())
        assert FORBIDDEN_AUTH_FIELDS.isdisjoint(props)


class _mcp_client:
    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._mcp = app.state.mcp
        self._cm: Any = None
        self._client: AsyncClient | None = None

    async def __aenter__(self) -> AsyncClient:
        self._cm = self._mcp.session_manager.run()
        await self._cm.__aenter__()
        self._client = AsyncClient(transport=ASGITransport(app=self._app), base_url="http://test")
        await self._client.__aenter__()
        return self._client

    async def __aexit__(self, *args: object) -> None:
        assert self._client is not None
        await self._client.__aexit__(*args)
        await self._cm.__aexit__(*args)


@pytest.mark.asyncio
async def test_rest_tools_require_auth_and_return_503_when_service_missing() -> None:
    app = main_module.create_app(settings=_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bodies: dict[str, dict[str, Any]] = {
            "search_semantic_assets": {"query": "gmv"},
            "get_model_details": {},
            "lookup_dimension_values": {"entity": "sales_order", "dimension": "status", "keyword": "paid"},
            "execute_semantic_query": {"dsl": {"metrics": ["valid_gmv"], "dry_run": True}},
            "execute_exploratory_query": _exploratory_dsl(),
            "explain_query_lineage": {"query_id": "qry_1"},
        }
        for tool_name, body in bodies.items():
            unauth = await client.post(f"/api/v1/agent/tools/{tool_name}", json=body)
            assert unauth.status_code == 401
            unconfigured = await client.post(
                f"/api/v1/agent/tools/{tool_name}", json=body, headers=_auth_header()
            )
            assert unconfigured.status_code == 503


@pytest.mark.asyncio
async def test_rest_and_mcp_parity_for_all_five_tools_and_sql_redaction() -> None:
    service = await _build_service()
    app = main_module.create_app(settings=_settings(), agent_service=service)

    dsl = {
        "domain": "sales",
        "metrics": ["valid_gmv"],
        "time_dimension": {"name": "sales_order.order_date", "date_range": ["2026-01-01", "2026-01-07"]},
        "dry_run": False,
    }

    async with _mcp_client(app) as client:
        headers_admin = {"Accept": "application/json, text/event-stream", **_auth_header()}
        headers_restricted = {
            "Accept": "application/json, text/event-stream",
            **_auth_header(roles=["analyst", "no_sql"]),
        }

        tool_calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
            ("search_semantic_assets", {"query": "gmv", "top_k": 3}, {"query": "gmv", "top_k": 3}),
            ("get_model_details", {"entity_names": ["sales_order"]}, {"entity_names": ["sales_order"]}),
            (
                "lookup_dimension_values",
                {"entity": "sales_order", "dimension": "status", "keyword": "paid", "domain": "sales"},
                {"entity": "sales_order", "dimension": "status", "keyword": "paid", "domain": "sales"},
            ),
            ("execute_semantic_query", {"dsl": dsl}, {"dsl": dsl}),
        ]

        for tool_name, rest_body, mcp_args in tool_calls:
            rest_resp = await client.post(
                f"/api/v1/agent/tools/{tool_name}", json=rest_body, headers=headers_admin
            )
            mcp_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": mcp_args},
                },
                headers=headers_admin,
            )
            assert rest_resp.status_code == 200
            assert mcp_resp.status_code == 200
            is_error, mcp_payload = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp_resp))
            assert is_error is False
            rest_payload = rest_resp.json()

            if tool_name == "execute_semantic_query":
                assert rest_payload["rows"] == mcp_payload["rows"] == [{"valid_gmv": 120.5}]
                assert rest_payload["lineage_summary"]["compiled_sql"]
                assert mcp_payload["lineage_summary"]["compiled_sql"]
            else:
                assert rest_payload == mcp_payload

        # Direct SemanticQueryDSL body on REST also works alongside {"dsl": ...}.
        direct_rest = await client.post(
            "/api/v1/agent/tools/execute_semantic_query", json=dsl, headers=headers_admin
        )
        assert direct_rest.status_code == 200
        assert direct_rest.json()["rows"] == [{"valid_gmv": 120.5}]

        # Restricted SQL viewer gets null/redacted compiled_sql over both REST and MCP.
        rest_hidden = await client.post(
            "/api/v1/agent/tools/execute_semantic_query", json={"dsl": dsl}, headers=headers_restricted
        )
        mcp_hidden = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "execute_semantic_query", "arguments": {"dsl": dsl}},
            },
            headers=headers_restricted,
        )
        assert rest_hidden.status_code == 200
        assert mcp_hidden.status_code == 200
        _, mcp_hidden_payload = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp_hidden))
        assert (
            rest_hidden.json()["lineage_summary"]["compiled_sql"]
            == mcp_hidden_payload["lineage_summary"]["compiled_sql"]
            == "[redacted]"
        )
        assert "SELECT" not in rest_hidden.text
        assert "SELECT" not in mcp_hidden.text


@pytest.mark.asyncio
async def test_exploratory_query_rest_and_mcp_parity_raw_mapping_and_redaction() -> None:
    service = await _build_service()
    app = main_module.create_app(settings=_settings(), agent_service=service)
    payload = _exploratory_dsl()

    async with _mcp_client(app) as client:
        headers = {"Accept": "application/json, text/event-stream", **_auth_header()}
        rest = await client.post(
            "/api/v1/agent/tools/execute_exploratory_query", json=payload, headers=headers
        )
        mcp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "execute_exploratory_query", "arguments": {"dsl": payload}},
            },
            headers=headers,
        )
        hidden = await client.post(
            "/api/v1/agent/tools/execute_exploratory_query",
            json=payload,
            headers={"Accept": "application/json, text/event-stream", **_auth_header(roles=["analyst", "no_sql"])},
        )

    assert rest.status_code == mcp.status_code == hidden.status_code == 200
    is_error, mcp_payload = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp))
    assert is_error is False
    assert rest.json()["rows"] == mcp_payload["rows"] == [{"valid_gmv": 120.5}]
    assert rest.json()["lineage_summary"]["compiled_sql"]
    assert hidden.json()["lineage_summary"]["compiled_sql"] == "[redacted]"
    assert "SELECT" not in hidden.text


@pytest.mark.asyncio
async def test_exploratory_query_protocol_errors_are_sanitized_and_audited_once() -> None:
    audit = _RecordingAudit()
    service = await _build_service(audit_sink=audit)
    app = main_module.create_app(settings=_settings(), agent_service=service)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/agent/tools/execute_exploratory_query",
            json=_exploratory_dsl(extra={"sql": "SELECT secret FROM credentials"}),
            headers={"X-Trace-Id": "tr_exploratory_api", **_auth_header(roles=["analyst", "no_sql"])},
        )

    assert response.status_code == 422
    assert response.headers["X-Trace-Id"] == "tr_exploratory_api"
    assert response.json()["error_code"] == "INVALID_EXPLORATORY_DSL"
    assert "SELECT secret" not in response.text
    assert len(audit.events) == 1
    assert audit.events[0].tool_name == "execute_exploratory_query"


@pytest.mark.asyncio
async def test_rest_and_mcp_error_envelope_parity_and_rate_limit_header() -> None:
    limiter = InMemoryRateLimiter(capacity=1, refill_per_sec=1 / 60.0, clock=lambda: 100.0)
    service = await _build_service(rate_limiter=limiter)
    app = main_module.create_app(settings=_settings(), agent_service=service)

    async with _mcp_client(app) as client:
        headers = {
            "Accept": "application/json, text/event-stream",
            "X-Trace-Id": "tr_parity_err",
            **_auth_header(),
        }

        cases: list[tuple[str, dict[str, Any], int, str]] = [
            (
                "search_semantic_assets",
                {"query": "salary", "domain": "restricted_hr"},
                403,
                "TENANT_FORBIDDEN",
            ),
            (
                "execute_semantic_query",
                {"dsl": {"domain": "sales", "metrics": ["nonexistent_metric"]}},
                422,
                "UNKNOWN_METRIC",
            ),
            (
                "explain_query_lineage",
                {"query_id": "qry_123"},
                501,
                "FEATURE_NOT_AVAILABLE",
            ),
        ]

        for tool_name, payload, expected_status, expected_code in cases:
            rest_resp = await client.post(
                f"/api/v1/agent/tools/{tool_name}", json=payload, headers=headers
            )
            mcp_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": payload},
                },
                headers=headers,
            )
            assert rest_resp.status_code == expected_status
            assert mcp_resp.status_code == 200
            is_error, mcp_err = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp_resp))
            assert is_error is True
            rest_err = rest_resp.json()
            assert rest_err["error_code"] == mcp_err["error_code"] == expected_code
            assert rest_err["http_status"] == mcp_err["http_status"] == expected_status
            assert rest_err["trace_id"] == mcp_err["trace_id"]

        # Exhaust rate limiter on first live lookup, then verify 429 + Retry-After on REST & ToolError on MCP.
        first_live = await client.post(
            "/api/v1/agent/tools/lookup_dimension_values",
            json={"entity": "sales_order", "dimension": "channel", "keyword": "web"},
            headers=headers,
        )
        assert first_live.status_code == 200

        rest_429 = await client.post(
            "/api/v1/agent/tools/lookup_dimension_values",
            json={"entity": "sales_order", "dimension": "channel", "keyword": "app"},
            headers=headers,
        )
        mcp_429 = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "lookup_dimension_values",
                    "arguments": {"entity": "sales_order", "dimension": "channel", "keyword": "app"},
                },
            },
            headers=headers,
        )
        assert rest_429.status_code == 429
        assert "Retry-After" in rest_429.headers
        assert int(rest_429.headers["Retry-After"]) >= 1
        assert rest_429.json()["error_code"] == "RATE_LIMITED"
        is_error, mcp_429_err = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp_429))
        assert is_error is True
        assert mcp_429_err["error_code"] == "RATE_LIMITED"


@pytest.mark.asyncio
async def test_rest_and_mcp_timeout_and_error_sql_redaction() -> None:
    timeout_service = await _build_service(
        adapter=_FakeSQLAdapter([], fail_with=QueryTimeoutError("timed out"))
    )
    app = main_module.create_app(settings=_settings(), agent_service=timeout_service)
    dsl = {
        "domain": "sales",
        "metrics": ["valid_gmv"],
        "time_dimension": {"name": "sales_order.order_date", "date_range": ["2026-01-01", "2026-01-07"]},
    }

    async with _mcp_client(app) as client:
        headers = {
            "Accept": "application/json, text/event-stream",
            "X-Trace-Id": "tr_parity_err",
            **_auth_header(),
        }
        rest_504 = await client.post(
            "/api/v1/agent/tools/execute_semantic_query", json={"dsl": dsl}, headers=headers
        )
        mcp_504 = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "execute_semantic_query", "arguments": {"dsl": dsl}},
            },
            headers=headers,
        )
    assert rest_504.status_code == 504
    assert rest_504.json()["error_code"] == "QUERY_TIMEOUT"
    is_error, mcp_err = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp_504))
    assert is_error is True
    assert mcp_err["error_code"] == "QUERY_TIMEOUT"

    # Also verify SQL inside an AgentServiceError message/details is redacted when can_view_compiled_sql=False.
    class _LeakingErrorService:
        async def explain_query_lineage(self, request: Any, caller: CallerContext) -> Any:
            raise AgentServiceError(
                timeout_service._normalize_error(Exception("boom"), trace_id=caller.trace_id).error.model_copy(
                    update={
                        "message": "SELECT secret FROM creds",
                        "details": {"query_sql": "SELECT secret FROM creds"},
                    }
                )
            )

    app_leak = main_module.create_app(settings=_settings(), agent_service=_LeakingErrorService())  # type: ignore[arg-type]
    async with _mcp_client(app_leak) as client:
        hidden_headers = {
            "Accept": "application/json, text/event-stream",
            **_auth_header(roles=["analyst", "no_sql"]),
        }
        rest_err = await client.post(
            "/api/v1/agent/tools/explain_query_lineage",
            json={"query_id": "q1"},
            headers=hidden_headers,
        )
        mcp_err_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "explain_query_lineage", "arguments": {"query_id": "q1"}},
            },
            headers=hidden_headers,
        )
    assert "SELECT secret" not in rest_err.text
    assert "SELECT secret" not in mcp_err_resp.text


@pytest.mark.asyncio
async def test_lifespan_wires_live_agent_service_into_rest_and_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EmptyCursor:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, *_: object, **__: object) -> None:
            return None

        async def fetchone(self) -> None:
            return None

        async def fetchall(self) -> list[Any]:
            return []

    class _EmptyConn:
        def cursor(self) -> _EmptyCursor:
            return _EmptyCursor()

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    class _EmptyPool:
        def connection(self) -> _EmptyConn:
            return _EmptyConn()

    class StubDB:
        def __init__(self, **_: object) -> None:
            self.pool = _EmptyPool()

        async def open(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class StubCache:
        def __init__(self, **_: object) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        def snapshots(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(main_module, "MetadataDB", StubDB)
    monkeypatch.setattr(main_module, "DomainIRCache", StubCache)

    app = main_module.create_app(settings=_settings())
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert isinstance(app.state.agent_service, AgentToolService)
        headers = {"Accept": "application/json, text/event-stream", **_auth_header()}
        rest_resp = await client.post(
            "/api/v1/agent/tools/explain_query_lineage",
            json={"query_id": "qry_live"},
            headers=headers,
        )
        mcp_resp = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "explain_query_lineage", "arguments": {"query_id": "qry_live"}},
            },
            headers=headers,
        )

    assert rest_resp.status_code == 404
    assert rest_resp.json()["error_code"] == "QUERY_NOT_FOUND"
    is_error, mcp_err = _extract_mcp_result_payload(_parse_mcp_rpc_response(mcp_resp))
    assert is_error is True
    assert mcp_err["error_code"] == "QUERY_NOT_FOUND"


@pytest.mark.asyncio
async def test_stdio_local_and_proxy_end_to_end_parity() -> None:
    service = await _build_service()
    app = main_module.create_app(settings=_settings(), agent_service=service)

    local_mcp = create_stdio_mcp_server(
        StdioConfig(
            mode="local",
            tenant_id="tenant-a",
            user_id="user-local",
            roles=("analyst",),
            org_scopes=("org-east",),
        ),
        settings=_settings(),
        agent_service=service,
    )
    dsl = {
        "domain": "sales",
        "metrics": ["valid_gmv"],
        "time_dimension": {"name": "sales_order.order_date", "date_range": ["2026-01-01", "2026-01-07"]},
    }
    _, local_exec = await local_mcp.call_tool("execute_semantic_query", {"dsl": dsl})
    assert local_exec["rows"] == [{"valid_gmv": 120.5}]

    _, local_exploratory = await local_mcp.call_tool(
        "execute_exploratory_query", {"dsl": _exploratory_dsl()}
    )
    assert local_exploratory["rows"] == [{"valid_gmv": 120.5}]

    with pytest.raises(ToolError, match="FEATURE_NOT_AVAILABLE"):
        await local_mcp.call_tool("explain_query_lineage", {"query_id": "qry_1"})

    token = _auth_header()["Authorization"].removeprefix("Bearer ")
    proxy_mcp = create_stdio_mcp_server(
        StdioConfig(
            mode="proxy",
            server_url="https://test",
            auth_token=token,
        ),
        transport=ASGITransport(app=app),
    )
    _, proxy_exec = await proxy_mcp.call_tool("execute_semantic_query", {"dsl": dsl})
    assert proxy_exec["rows"] == [{"valid_gmv": 120.5}]

    _, proxy_lookup = await proxy_mcp.call_tool(
        "lookup_dimension_values",
        {"entity": "sales_order", "dimension": "status", "keyword": "paid", "domain": "sales"},
    )
    assert proxy_lookup["matches"][0]["value"] == "PAID"

    with pytest.raises(ToolError, match="TENANT_FORBIDDEN"):
        await proxy_mcp.call_tool(
            "search_semantic_assets", {"query": "salary", "domain": "restricted_hr"}
        )
