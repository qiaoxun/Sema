from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

import anyio

from semantic_layer.auth.context import CallerContext
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError
from semantic_layer.retrieval.assets import AssetType
from semantic_layer.retrieval.embeddings import EmbeddingClient, EmbeddingError
from semantic_layer.retrieval.models import (
    SearchAssetsRequest,
    SearchAssetsResponse,
    SearchEntityHit,
    SearchGlossaryHit,
    SearchMetricHit,
    SearchVerifiedQueryHit,
)
from semantic_layer.retrieval.tokenizer import tokenize_text
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot

_ALL_ASSET_TYPES: tuple[AssetType, ...] = (
    "entity",
    "metric",
    "glossary",
    "verified_query",
)
_TRGM_TIEBREAK_WEIGHT = 1e-6


@dataclass(frozen=True, slots=True)
class SemanticAssetCandidate:
    """Raw candidate row returned by SemanticAssetStore prior to RRF fusion."""

    domain: str
    version_id: str
    asset_type: AssetType
    asset_name: str
    metadata_json: dict[str, Any]
    search_text: str
    vec_rank: int | None = None
    bm25_rank: int | None = None
    trgm_score: float = 0.0


@runtime_checkable
class SemanticAssetStore(Protocol):
    """Persistence interface for hybrid semantic asset candidate retrieval."""

    async def search_candidates(
        self,
        *,
        version_ids: Sequence[str],
        tokenized_query: str,
        raw_query: str,
        query_embedding: Sequence[float] | None,
        asset_types: Sequence[AssetType],
        candidate_limit: int,
    ) -> list[SemanticAssetCandidate]: ...


def _format_pgvector_literal(embedding: Sequence[float]) -> str:
    formatted: list[str] = []
    for item in embedding:
        val = float(item)
        if not math.isfinite(val):
            raise ValueError("query_embedding must contain only finite numbers")
        formatted.append(f"{val:.8g}")
    return f"[{','.join(formatted)}]"


class PostgresSemanticAssetStore:
    """PostgreSQL pgvector + tsvector + pg_trgm candidate store over MetadataDB."""

    def __init__(self, db: MetadataDB) -> None:
        self._db = db

    @staticmethod
    def build_search_sql(
        *,
        version_ids: Sequence[str],
        tokenized_query: str,
        raw_query: str,
        query_embedding: Sequence[float] | None,
        asset_types: Sequence[AssetType],
        candidate_limit: int,
    ) -> tuple[str, tuple[Any, ...]]:
        """Build a single parameterized CTE query combining vector, BM25, and trigram recall."""
        if candidate_limit < 1:
            raise ValueError("candidate_limit must be >= 1")
        version_list = [str(v) for v in version_ids]
        type_list = [str(t) for t in asset_types]
        params: list[Any] = []

        ctes: list[str] = []
        union_parts: list[str] = []

        if query_embedding is not None:
            vec_literal = _format_pgvector_literal(query_embedding)
            ctes.append(
                """
vec_candidates AS (
    SELECT
        sa.id,
        ROW_NUMBER() OVER (
            ORDER BY sa.embedding <=> %s::vector ASC, sa.id ASC
        )::integer AS vec_rank
    FROM semantic_assets sa
    WHERE sa.version_id = ANY(%s::uuid[])
      AND sa.asset_type = ANY(%s)
      AND sa.embedding IS NOT NULL
    ORDER BY sa.embedding <=> %s::vector ASC, sa.id ASC
    LIMIT %s
)"""
            )
            params.extend(
                [vec_literal, version_list, type_list, vec_literal, candidate_limit]
            )
            union_parts.append("SELECT id FROM vec_candidates")

        ctes.append(
            """
bm25_candidates AS (
    SELECT
        sa.id,
        ROW_NUMBER() OVER (
            ORDER BY ts_rank_cd(sa.tsv, plainto_tsquery('simple', %s)) DESC, sa.id ASC
        )::integer AS bm25_rank
    FROM semantic_assets sa
    WHERE sa.version_id = ANY(%s::uuid[])
      AND sa.asset_type = ANY(%s)
      AND sa.tsv @@ plainto_tsquery('simple', %s)
    ORDER BY ts_rank_cd(sa.tsv, plainto_tsquery('simple', %s)) DESC, sa.id ASC
    LIMIT %s
)"""
        )
        params.extend(
            [
                tokenized_query,
                version_list,
                type_list,
                tokenized_query,
                tokenized_query,
                candidate_limit,
            ]
        )
        union_parts.append("SELECT id FROM bm25_candidates")

        ctes.append(
            """
trgm_candidates AS (
    SELECT
        sa.id,
        similarity(sa.search_text, %s)::double precision AS trgm_score
    FROM semantic_assets sa
    WHERE sa.version_id = ANY(%s::uuid[])
      AND sa.asset_type = ANY(%s)
      AND similarity(sa.search_text, %s) > 0
    ORDER BY trgm_score DESC, sa.id ASC
    LIMIT %s
)"""
        )
        params.extend(
            [raw_query, version_list, type_list, raw_query, candidate_limit]
        )
        union_parts.append("SELECT id FROM trgm_candidates")

        ctes.append(
            f"""
candidate_ids AS (
    {' UNION '.join(union_parts)}
)"""
        )

        if query_embedding is not None:
            vec_select = "v.vec_rank"
            vec_join = "LEFT JOIN vec_candidates v ON v.id = c.id"
        else:
            vec_select = "NULL::integer AS vec_rank"
            vec_join = ""

        sql = (
            "WITH "
            + ",\n".join(cte.strip() for cte in ctes)
            + f"""
SELECT
    d.name AS domain,
    sa.version_id::text AS version_id,
    sa.asset_type,
    sa.asset_name,
    sa.metadata_json,
    sa.search_text,
    {vec_select},
    b.bm25_rank,
    COALESCE(t.trgm_score, similarity(sa.search_text, %s), 0.0)::double precision AS trgm_score
FROM candidate_ids c
JOIN semantic_assets sa ON sa.id = c.id
JOIN domains d ON d.id = sa.domain_id
{vec_join}
LEFT JOIN bm25_candidates b ON b.id = c.id
LEFT JOIN trgm_candidates t ON t.id = c.id
"""
        )
        params.append(raw_query)
        return sql.strip(), tuple(params)

    async def search_candidates(
        self,
        *,
        version_ids: Sequence[str],
        tokenized_query: str,
        raw_query: str,
        query_embedding: Sequence[float] | None,
        asset_types: Sequence[AssetType],
        candidate_limit: int,
    ) -> list[SemanticAssetCandidate]:
        if not version_ids or not asset_types:
            return []

        sql, params = self.build_search_sql(
            version_ids=version_ids,
            tokenized_query=tokenized_query,
            raw_query=raw_query,
            query_embedding=query_embedding,
            asset_types=asset_types,
            candidate_limit=candidate_limit,
        )
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()

        return [
            SemanticAssetCandidate(
                domain=str(row[0]),
                version_id=str(row[1]),
                asset_type=row[2],
                asset_name=str(row[3]),
                metadata_json=dict(row[4]) if isinstance(row[4], dict) else {},
                search_text=str(row[5]),
                vec_rank=int(row[6]) if row[6] is not None else None,
                bm25_rank=int(row[7]) if row[7] is not None else None,
                trgm_score=float(row[8]) if row[8] is not None else 0.0,
            )
            for row in rows
        ]


def _is_tenant_allowed(snapshot: DomainSnapshot, tenant_id: str) -> bool:
    return snapshot.tenant_id == tenant_id


def _visible_dimension_names(raw_dimensions: Any) -> list[str]:
    if not isinstance(raw_dimensions, list):
        return []
    names: list[str] = []
    for item in raw_dimensions:
        if isinstance(item, dict):
            if item.get("hidden") is True:
                continue
            name = item.get("name")
            if name:
                names.append(str(name))
        elif isinstance(item, str) and item:
            names.append(item)
    return names


class HybridSearchService:
    """Tenant-scoped hybrid vector + BM25 + pg_trgm retrieval service using RRF fusion."""

    def __init__(
        self,
        *,
        ir_cache: DomainIRCache,
        asset_store: SemanticAssetStore,
        embedding_client: EmbeddingClient | None = None,
        w_vec: float = 0.6,
        w_bm25: float = 0.4,
        rrf_k: int = 60,
        candidate_multiplier: int = 4,
        tokenizer: Callable[[str], str] = tokenize_text,
    ) -> None:
        if rrf_k < 1:
            raise ValueError("rrf_k must be >= 1")
        if candidate_multiplier < 1:
            raise ValueError("candidate_multiplier must be >= 1")
        self._ir_cache = ir_cache
        self._asset_store = asset_store
        self._embedding_client = embedding_client
        self._w_vec = w_vec
        self._w_bm25 = w_bm25
        self._rrf_k = rrf_k
        self._candidate_multiplier = candidate_multiplier
        self._tokenizer = tokenizer

    def update_runtime_config(
        self,
        *,
        embedding_client: EmbeddingClient | None,
        w_vec: float,
        w_bm25: float,
    ) -> None:
        """Hot-update embedding client and hybrid search fusion weights."""
        self._embedding_client = embedding_client
        self._w_vec = w_vec
        self._w_bm25 = w_bm25

    def _resolve_visible_snapshots(
        self,
        domain: str | None,
        caller: CallerContext,
    ) -> list[DomainSnapshot]:
        all_snapshots = self._ir_cache.snapshots()
        if domain is not None:
            snap = all_snapshots.get(domain)
            if snap is None:
                visible_domains = sorted(
                    name
                    for name, item in all_snapshots.items()
                    if _is_tenant_allowed(item, caller.tenant_id)
                )
                raise DSLValidationError(
                    SelfHealingError(
                        error_code="UNKNOWN_DOMAIN",
                        http_status=422,
                        retryable_by_agent=True,
                        message=f"Domain '{domain}' does not exist or is not published.",
                        details={"domain": domain, "available_domains": visible_domains},
                        suggested_fix=(
                            f"Use one of the available domains: {', '.join(visible_domains)}"
                            if visible_domains
                            else "Omit the domain filter to search all visible domains."
                        ),
                    )
                )
            if not _is_tenant_allowed(snap, caller.tenant_id):
                raise DSLValidationError(
                    SelfHealingError(
                        error_code="TENANT_FORBIDDEN",
                        http_status=403,
                        retryable_by_agent=False,
                        message=(
                            f"Tenant '{caller.tenant_id}' is not authorized for "
                            f"domain '{domain}'."
                        ),
                        details={"domain": domain},
                        suggested_fix=(
                            "Omit the domain filter or request a domain authorized for your tenant."
                        ),
                    )
                )
            return [snap]

        return [
            snap
            for snap in all_snapshots.values()
            if _is_tenant_allowed(snap, caller.tenant_id)
        ]

    def _score_candidate(self, candidate: SemanticAssetCandidate) -> float:
        score = 0.0
        if candidate.vec_rank is not None and candidate.vec_rank >= 1:
            score += self._w_vec / (self._rrf_k + candidate.vec_rank)
        if candidate.bm25_rank is not None and candidate.bm25_rank >= 1:
            score += self._w_bm25 / (self._rrf_k + candidate.bm25_rank)
        clamped_trgm = max(0.0, min(1.0, float(candidate.trgm_score)))
        score += _TRGM_TIEBREAK_WEIGHT * clamped_trgm
        return score

    async def search(
        self,
        request: SearchAssetsRequest,
        caller: CallerContext,
    ) -> SearchAssetsResponse:
        """Execute tenant-scoped hybrid retrieval and return top_k global hits grouped by type."""
        visible_snapshots = self._resolve_visible_snapshots(request.domain, caller)
        if not visible_snapshots:
            return SearchAssetsResponse(
                search_mode="lexical_fallback" if self._embedding_client is None else "hybrid",
                degraded=self._embedding_client is None,
            )

        requested_types: tuple[AssetType, ...] = (
            tuple(dict.fromkeys(request.asset_types))
            if request.asset_types
            else _ALL_ASSET_TYPES
        )

        tokenized_query = ""
        query_embedding: list[float] | None = None
        search_mode: Literal["hybrid", "lexical_fallback"] = "hybrid"
        degraded = False

        async def _compute_tokens() -> None:
            nonlocal tokenized_query
            tokenized_query = self._tokenizer(request.query)

        async def _compute_embedding() -> None:
            nonlocal query_embedding, search_mode, degraded
            if self._embedding_client is None:
                search_mode = "lexical_fallback"
                degraded = True
                return
            try:
                query_embedding = await self._embedding_client.embed_query(request.query)
            except EmbeddingError:
                query_embedding = None
                search_mode = "lexical_fallback"
                degraded = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(_compute_embedding)
            tg.start_soon(_compute_tokens)

        allowed_versions = {snap.version_id: snap.domain for snap in visible_snapshots}
        candidates = await self._asset_store.search_candidates(
            version_ids=[snap.version_id for snap in visible_snapshots],
            tokenized_query=tokenized_query,
            raw_query=request.query,
            query_embedding=query_embedding,
            asset_types=requested_types,
            candidate_limit=request.top_k * self._candidate_multiplier,
        )

        allowed_type_set = set(requested_types)
        scored: list[tuple[float, SemanticAssetCandidate]] = []
        for candidate in candidates:
            if candidate.version_id not in allowed_versions:
                continue
            if candidate.asset_type not in allowed_type_set:
                continue
            scored.append((self._score_candidate(candidate), candidate))

        scored.sort(
            key=lambda item: (
                -item[0],
                item[1].domain,
                item[1].asset_type,
                item[1].asset_name,
            )
        )

        entities: list[SearchEntityHit] = []
        metrics: list[SearchMetricHit] = []
        glossary: list[SearchGlossaryHit] = []
        verified_queries: list[SearchVerifiedQueryHit] = []

        for score, cand in scored[: request.top_k]:
            meta = cand.metadata_json
            if cand.asset_type == "entity":
                entities.append(
                    SearchEntityHit(
                        domain=cand.domain,
                        name=str(meta.get("name") or cand.asset_name),
                        display_name=meta.get("display_name"),
                        summary=meta.get("description") or meta.get("summary"),
                        caveats=[str(c) for c in (meta.get("caveats") or ())],
                        dimensions=_visible_dimension_names(meta.get("dimensions")),
                        score=score,
                    )
                )
            elif cand.asset_type == "metric":
                metrics.append(
                    SearchMetricHit(
                        domain=cand.domain,
                        name=str(meta.get("name") or cand.asset_name),
                        display_name=meta.get("display_name"),
                        entity=meta.get("entity"),
                        type=meta.get("type"),
                        description=meta.get("description"),
                        unit=meta.get("unit"),
                        synonyms=[str(s) for s in (meta.get("synonyms") or ())],
                        score=score,
                    )
                )
            elif cand.asset_type == "glossary":
                glossary.append(
                    SearchGlossaryHit(
                        domain=cand.domain,
                        term=str(meta.get("term") or cand.asset_name),
                        synonyms=[str(s) for s in (meta.get("synonyms") or ())],
                        definition=meta.get("definition"),
                        mapped_metrics=[str(m) for m in (meta.get("mapped_metrics") or ())],
                        score=score,
                    )
                )
            elif cand.asset_type == "verified_query":
                dsl_raw = meta.get("dsl")
                verified_queries.append(
                    SearchVerifiedQueryHit(
                        domain=cand.domain,
                        id=str(meta.get("id") or cand.asset_name),
                        question=str(meta.get("question") or ""),
                        metrics=[str(m) for m in (meta.get("metrics") or ())],
                        dimensions=[str(d) for d in (meta.get("dimensions") or ())],
                        dsl=dict(dsl_raw) if isinstance(dsl_raw, dict) else {},
                        score=score,
                    )
                )

        return SearchAssetsResponse(
            entities=entities,
            metrics=metrics,
            glossary=glossary,
            verified_queries=verified_queries,
            search_mode=search_mode,
            degraded=degraded,
        )
