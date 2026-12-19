from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import anyio
import anyio.lowlevel
import httpx
import pytest
from pydantic import ValidationError

from semantic_layer.auth.context import CallerContext
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.retrieval.assets import AssetType
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.retrieval.models import (
    AgentToolErrorPayload,
    DomainSummaryModel,
    EntityDetailModel,
    EnumMatchItem,
    ExecuteSemanticQueryResponse,
    ExplainQueryLineageRequest,
    ExplainQueryLineageResponse,
    GetModelDetailsRequest,
    GetModelDetailsResponse,
    LineageSummaryModel,
    LookupDimensionValuesRequest,
    LookupDimensionValuesResponse,
    MetricDetailModel,
    OutputColumnModel,
    SearchAssetsRequest,
    SearchAssetsResponse,
)
from semantic_layer.retrieval.search import (
    HybridSearchService,
    PostgresSemanticAssetStore,
    SemanticAssetCandidate,
)
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot


def _caller(tenant_id: str = "tenant-a") -> CallerContext:
    return CallerContext(
        tenant_id=tenant_id,
        user_id="user-1",
        roles=("analyst",),
        trace_id="tr_test_123",
    )


@dataclass
class _FakeDomainStore:
    versions: dict[str, DomainSnapshot]

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return list(self.versions.values())

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.versions.get(domain)

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {k: v.version_id for k, v in self.versions.items()}


async def _make_ir_cache(snapshots: list[DomainSnapshot]) -> DomainIRCache:
    store = _FakeDomainStore(versions={snap.domain: snap for snap in snapshots})
    cache = DomainIRCache(store=store, listen_dsn=None)
    await cache.warm_up()
    return cache


class _RecordingAssetStore:
    def __init__(self, candidates: list[SemanticAssetCandidate]) -> None:
        self.candidates = candidates
        self.calls: list[dict[str, Any]] = []

    async def search_candidates(
        self,
        *,
        version_ids: list[str] | tuple[str, ...],
        tokenized_query: str,
        raw_query: str,
        query_embedding: list[float] | tuple[float, ...] | None,
        asset_types: list[AssetType] | tuple[AssetType, ...],
        candidate_limit: int,
    ) -> list[SemanticAssetCandidate]:
        self.calls.append(
            {
                "version_ids": list(version_ids),
                "tokenized_query": tokenized_query,
                "raw_query": raw_query,
                "query_embedding": list(query_embedding) if query_embedding is not None else None,
                "asset_types": list(asset_types),
                "candidate_limit": candidate_limit,
            }
        )
        return list(self.candidates)


def _embedding_client(
    vectors: list[float] | None = None,
    *,
    status_code: int = 200,
) -> EmbeddingClient:
    vec = vectors if vectors is not None else [0.5, 0.5, 0.5, 0.5]

    def handler(_request: httpx.Request) -> httpx.Response:
        if status_code >= 400:
            return httpx.Response(status_code, json={"error": "upstream failed"})
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": vec}]})

    return EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=len(vec),
        circuit_fail_threshold=2,
        transport=httpx.MockTransport(handler),
    )


def test_request_models_forbid_extra_and_exclude_auth_fields() -> None:
    forbidden_auth_fields = {"tenant_id", "user_id", "roles", "org_scopes"}
    request_models = (
        SearchAssetsRequest,
        GetModelDetailsRequest,
        LookupDimensionValuesRequest,
        ExplainQueryLineageRequest,
    )

    for model_cls in request_models:
        schema_text = json.dumps(model_cls.model_json_schema())
        for auth_field in forbidden_auth_fields:
            assert auth_field not in model_cls.model_fields
            assert auth_field not in schema_text

    with pytest.raises(ValidationError):
        SearchAssetsRequest(query="gmv", tenant_id="evil")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        GetModelDetailsRequest(entity_names=["sales_order"], user_id="u1")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        LookupDimensionValuesRequest(
            entity="sales_order", dimension="region", roles=["admin"]  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        ExplainQueryLineageRequest(query_id="qry_1", org_scopes=["org-1"])  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        SearchAssetsRequest(query="", top_k=5)

    with pytest.raises(ValidationError):
        SearchAssetsRequest(query="gmv", top_k=51)

    with pytest.raises(ValidationError):
        LookupDimensionValuesRequest(entity="sales_order", dimension="region", limit=101)


def test_response_and_error_dtos_construct_cleanly() -> None:
    details = GetModelDetailsResponse(
        domains=[DomainSummaryModel(domain="sales", datasource="prod_pg")],
        entities=[EntityDetailModel(domain="sales", name="sales_order", primary_key="id")],
        metrics=[MetricDetailModel(domain="sales", name="valid_gmv", type="simple")],
    )
    assert details.entities[0].primary_key == "id"

    enum_resp = LookupDimensionValuesResponse(
        entity="sales_order",
        dimension="region",
        matches=[
            EnumMatchItem(
                value="EAST_CHINA",
                aliases=["华东", "华东区"],
                confidence=1.0,
                source="dictionary",
            )
        ],
    )
    assert enum_resp.matches[0].source == "dictionary"

    exec_resp = ExecuteSemanticQueryResponse(
        query_id="qry_1",
        trace_id="tr_1",
        dry_run=False,
        columns=[
            OutputColumnModel(
                name="valid_gmv", type="decimal", role="metric", non_additive=False
            )
        ],
        rows=[{"valid_gmv": "100.50"}],
        row_count=1,
        execution_time_ms=12,
        lineage_summary=LineageSummaryModel(
            datasource="prod_pg",
            applied_filters=["[RLS] sales_order.tenant_id = '<redacted>'"],
            metric_definitions={"valid_gmv": "SUM(total_amount)"},
            compiled_sql=None,
        ),
    )
    assert exec_resp.lineage_summary.compiled_sql is None

    lineage_resp = ExplainQueryLineageResponse(query_id="qry_1", trace_id="tr_1")
    assert lineage_resp.status == "not_implemented"

    err = AgentToolErrorPayload(
        error_code="TENANT_FORBIDDEN",
        http_status=403,
        retryable_by_agent=False,
        message="Forbidden",
        trace_id="tr_1",
    )
    assert err.to_dict()["trace_id"] == "tr_1"


@pytest.mark.asyncio
async def test_hybrid_search_rrf_fusion_tie_break_top_k_and_hidden_dim_filter() -> None:
    cache = await _make_ir_cache(
        [
            DomainSnapshot(
                domain="sales",
                version_id="11111111-1111-1111-1111-111111111111",
                compiled_ir={},
                tenant_id="tenant-a",
            )
        ]
    )
    candidates = [
        # Only vector rank 1 -> 0.6/61 = 0.009836
        SemanticAssetCandidate(
            domain="sales",
            version_id="11111111-1111-1111-1111-111111111111",
            asset_type="glossary",
            asset_name="gmv_term",
            metadata_json={"term": "gmv_term", "synonyms": ["成交额"], "mapped_metrics": ["valid_gmv"]},
            search_text="gmv_term 成交额",
            vec_rank=1,
            bm25_rank=None,
            trgm_score=0.2,
        ),
        # Both vec_rank 2 & bm25_rank 1 -> 0.6/62 + 0.4/61 = 0.016235 (highest!)
        SemanticAssetCandidate(
            domain="sales",
            version_id="11111111-1111-1111-1111-111111111111",
            asset_type="metric",
            asset_name="valid_gmv",
            metadata_json={
                "name": "valid_gmv",
                "display_name": "有效成交额",
                "type": "derived",
                "entity": "sales_order",
                "description": "有效订单成交额",
                "synonyms": ["有效GMV"],
            },
            search_text="valid_gmv 有效成交额",
            vec_rank=2,
            bm25_rank=1,
            trgm_score=0.5,
        ),
        # Tied RRF with gmv_term (vec_rank=1, bm25_rank=None), higher trgm_score -> ranks ahead
        SemanticAssetCandidate(
            domain="sales",
            version_id="11111111-1111-1111-1111-111111111111",
            asset_type="entity",
            asset_name="sales_order",
            metadata_json={
                "name": "sales_order",
                "display_name": "销售订单",
                "description": "交易订单",
                "caveats": ["排除测试订单"],
                "dimensions": [
                    {"name": "region", "type": "string"},
                    {"name": "is_test", "type": "integer", "hidden": True},
                ],
            },
            search_text="sales_order 销售订单",
            vec_rank=1,
            bm25_rank=None,
            trgm_score=0.8,
        ),
        # Verified query with lower score (dropped when top_k=3)
        SemanticAssetCandidate(
            domain="sales",
            version_id="11111111-1111-1111-1111-111111111111",
            asset_type="verified_query",
            asset_name="vq_1",
            metadata_json={
                "id": "vq_1",
                "question": "各区域成交额",
                "metrics": ["valid_gmv"],
                "dimensions": ["region"],
                "dsl": {"metrics": ["valid_gmv"]},
            },
            search_text="各区域成交额",
            vec_rank=5,
            bm25_rank=None,
            trgm_score=0.1,
        ),
    ]
    store = _RecordingAssetStore(candidates)
    service = HybridSearchService(
        ir_cache=cache,
        asset_store=store,
        embedding_client=_embedding_client([0.1, 0.2, 0.3, 0.4]),
    )

    resp = await service.search(
        SearchAssetsRequest(query="有效成交额 valid_gmv", top_k=3),
        _caller(),
    )

    assert isinstance(resp, SearchAssetsResponse)
    assert resp.search_mode == "hybrid"
    assert resp.degraded is False
    # Global top_k=3 across grouped assets: valid_gmv (metric), sales_order (entity), gmv_term (glossary)
    assert [m.name for m in resp.metrics] == ["valid_gmv"]
    assert [e.name for e in resp.entities] == ["sales_order"]
    assert [g.term for g in resp.glossary] == ["gmv_term"]
    assert resp.verified_queries == []
    # Hidden dimension must never leak
    assert resp.entities[0].dimensions == ["region"]
    assert store.calls[0]["candidate_limit"] == 12
    assert store.calls[0]["query_embedding"] == [0.1, 0.2, 0.3, 0.4]
    assert "valid" in store.calls[0]["tokenized_query"]
    assert "成交额" in store.calls[0]["tokenized_query"]


@pytest.mark.asyncio
async def test_hybrid_search_runs_embedding_and_tokenization_concurrently() -> None:
    cache = await _make_ir_cache(
        [
            DomainSnapshot(
                domain="sales",
                version_id="11111111-1111-1111-1111-111111111111",
                compiled_ir={},
                tenant_id="tenant-a",
            )
        ]
    )
    events: list[str] = []

    class SlowAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            events.append("embed_start")
            await anyio.lowlevel.checkpoint()
            events.append("embed_end")
            return httpx.Response(200, json={"data": [{"embedding": [0.25, 0.75]}]})

    client = EmbeddingClient(
        base_url="http://embed.local/v1",
        model="bge-m3",
        expected_dim=2,
        transport=SlowAsyncTransport(),
    )
    store = _RecordingAssetStore([])

    def fake_tokenize(text: str) -> str:
        events.append("tokenize")
        return text.lower()

    service = HybridSearchService(
        ir_cache=cache,
        asset_store=store,
        embedding_client=client,
        tokenizer=fake_tokenize,
    )

    await service.search(
        SearchAssetsRequest(query="SalesOrder", asset_types=["entity"], top_k=2),
        _caller(),
    )

    assert events == ["embed_start", "tokenize", "embed_end"]
    assert store.calls[0]["asset_types"] == ["entity"]


@pytest.mark.asyncio
async def test_hybrid_search_degrades_to_lexical_fallback_on_embedding_error() -> None:
    cache = await _make_ir_cache(
        [
            DomainSnapshot(
                domain="sales",
                version_id="11111111-1111-1111-1111-111111111111",
                compiled_ir={},
                tenant_id="tenant-a",
            )
        ]
    )
    store = _RecordingAssetStore(
        [
            SemanticAssetCandidate(
                domain="sales",
                version_id="11111111-1111-1111-1111-111111111111",
                asset_type="metric",
                asset_name="valid_gmv",
                metadata_json={"name": "valid_gmv"},
                search_text="valid_gmv",
                vec_rank=None,
                bm25_rank=1,
                trgm_score=0.6,
            )
        ]
    )
    service = HybridSearchService(
        ir_cache=cache,
        asset_store=store,
        embedding_client=_embedding_client(status_code=503),
    )

    resp = await service.search(SearchAssetsRequest(query="valid_gmv"), _caller())

    assert resp.search_mode == "lexical_fallback"
    assert resp.degraded is True
    assert store.calls[0]["query_embedding"] is None
    assert [m.name for m in resp.metrics] == ["valid_gmv"]


@pytest.mark.asyncio
async def test_hybrid_search_tenant_scoping_and_forbidden_domain() -> None:
    public_vid = "11111111-1111-1111-1111-111111111111"
    restricted_vid = "22222222-2222-2222-2222-222222222222"
    cache = await _make_ir_cache(
        [
            DomainSnapshot(
                domain="public_sales",
                version_id=public_vid,
                compiled_ir={},
                tenant_id="tenant-a",
            ),
            DomainSnapshot(
                domain="vip_finance",
                version_id=restricted_vid,
                compiled_ir={},
                tenant_id="tenant-vip",
            ),
        ]
    )
    # Include a stray restricted candidate to verify defense-in-depth filtering
    store = _RecordingAssetStore(
        [
            SemanticAssetCandidate(
                domain="public_sales",
                version_id=public_vid,
                asset_type="metric",
                asset_name="gmv",
                metadata_json={"name": "gmv"},
                search_text="gmv",
                vec_rank=1,
                bm25_rank=1,
            ),
            SemanticAssetCandidate(
                domain="vip_finance",
                version_id=restricted_vid,
                asset_type="metric",
                asset_name="secret_margin",
                metadata_json={"name": "secret_margin"},
                search_text="secret_margin",
                vec_rank=1,
                bm25_rank=1,
            ),
        ]
    )
    service = HybridSearchService(
        ir_cache=cache,
        asset_store=store,
        embedding_client=_embedding_client(),
    )

    # domain=None omits restricted domain from store query and drops any leaked candidates
    resp = await service.search(SearchAssetsRequest(query="gmv"), _caller("tenant-a"))
    assert store.calls[0]["version_ids"] == [public_vid]
    assert [m.name for m in resp.metrics] == ["gmv"]

    # Explicit restricted domain raises 403 TENANT_FORBIDDEN
    with pytest.raises(DSLValidationError) as exc_info:
        await service.search(
            SearchAssetsRequest(query="margin", domain="vip_finance"),
            _caller("tenant-a"),
        )
    assert exc_info.value.error.http_status == 403
    assert exc_info.value.error.error_code == "TENANT_FORBIDDEN"

    # Explicit nonexistent domain raises 422 UNKNOWN_DOMAIN
    with pytest.raises(DSLValidationError) as unknown_exc:
        await service.search(
            SearchAssetsRequest(query="margin", domain="missing_domain"),
            _caller("tenant-a"),
        )
    assert unknown_exc.value.error.http_status == 422
    assert unknown_exc.value.error.error_code == "UNKNOWN_DOMAIN"


@pytest.mark.asyncio
async def test_hybrid_search_returns_empty_without_hitting_store_when_no_visible_domains() -> None:
    cache = await _make_ir_cache(
        [
            DomainSnapshot(
                domain="vip_only",
                version_id="22222222-2222-2222-2222-222222222222",
                compiled_ir={},
                tenant_id="tenant-vip",
            )
        ]
    )
    store = _RecordingAssetStore([])
    service = HybridSearchService(
        ir_cache=cache,
        asset_store=store,
        embedding_client=_embedding_client(),
    )

    resp = await service.search(SearchAssetsRequest(query="gmv"), _caller("tenant-other"))
    assert resp.entities == []
    assert resp.metrics == []
    assert resp.glossary == []
    assert resp.verified_queries == []
    assert store.calls == []


def test_postgres_semantic_asset_store_builds_parameterized_hybrid_and_lexical_sql() -> None:
    version_ids = ["11111111-1111-1111-1111-111111111111"]
    asset_types: list[AssetType] = ["entity", "metric"]

    hybrid_sql, hybrid_params = PostgresSemanticAssetStore.build_search_sql(
        version_ids=version_ids,
        tokenized_query="valid gmv 成交额",
        raw_query="valid_gmv 成交额",
        query_embedding=[0.1, 0.2, 0.3],
        asset_types=asset_types,
        candidate_limit=20,
    )
    assert "embedding <=> %s::vector" in hybrid_sql
    assert "ts_rank_cd(sa.tsv, plainto_tsquery('simple', %s))" in hybrid_sql
    assert "similarity(sa.search_text, %s)" in hybrid_sql
    assert "sa.version_id = ANY(%s::uuid[])" in hybrid_sql
    assert "sa.asset_type = ANY(%s)" in hybrid_sql
    assert "valid_gmv 成交额" not in hybrid_sql
    assert "[0.1,0.2,0.3]" in hybrid_params
    assert hybrid_sql.count("%s") == len(hybrid_params)

    lexical_sql, lexical_params = PostgresSemanticAssetStore.build_search_sql(
        version_ids=version_ids,
        tokenized_query="valid gmv",
        raw_query="valid_gmv",
        query_embedding=None,
        asset_types=asset_types,
        candidate_limit=20,
    )
    assert "embedding <=>" not in lexical_sql
    assert "NULL::integer AS vec_rank" in lexical_sql
    assert "ts_rank_cd(sa.tsv, plainto_tsquery('simple', %s))" in lexical_sql
    assert "similarity(sa.search_text, %s)" in lexical_sql
    assert lexical_sql.count("%s") == len(lexical_params)


@pytest.mark.asyncio
async def test_postgres_semantic_asset_store_executes_query_and_maps_rows() -> None:
    vid = "11111111-1111-1111-1111-111111111111"
    cursor = AsyncMock()
    cursor.fetchall.return_value = [
        (
            "sales",
            vid,
            "metric",
            "valid_gmv",
            {"name": "valid_gmv", "description": "GMV"},
            "valid_gmv GMV",
            1,
            2,
            0.75,
        )
    ]
    cursor_ctx = AsyncMock()
    cursor_ctx.__aenter__.return_value = cursor

    conn = AsyncMock()
    conn.cursor = lambda: cursor_ctx
    conn_ctx = AsyncMock()
    conn_ctx.__aenter__.return_value = conn

    pool = AsyncMock()
    pool.connection = lambda: conn_ctx

    class _FakeDB:
        def __init__(self, p: Any) -> None:
            self.pool = p

    store = PostgresSemanticAssetStore(_FakeDB(pool))  # type: ignore[arg-type]
    rows = await store.search_candidates(
        version_ids=[vid],
        tokenized_query="valid gmv",
        raw_query="valid_gmv",
        query_embedding=[0.1, 0.2],
        asset_types=["metric"],
        candidate_limit=10,
    )

    assert len(rows) == 1
    assert rows[0] == SemanticAssetCandidate(
        domain="sales",
        version_id=vid,
        asset_type="metric",
        asset_name="valid_gmv",
        metadata_json={"name": "valid_gmv", "description": "GMV"},
        search_text="valid_gmv GMV",
        vec_rank=1,
        bm25_rank=2,
        trgm_score=0.75,
    )
    cursor.execute.assert_awaited_once()

    empty_rows = await store.search_candidates(
        version_ids=[],
        tokenized_query="valid gmv",
        raw_query="valid_gmv",
        query_embedding=None,
        asset_types=["metric"],
        candidate_limit=10,
    )
    assert empty_rows == []
