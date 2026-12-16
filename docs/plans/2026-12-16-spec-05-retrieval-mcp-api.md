# Spec 05 Hybrid Retrieval, Enum Resolution & Agent API Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task.

**Goal:** Implement Spec 05 ([05-retrieval-mcp-api.md](../spec/05-retrieval-mcp-api.md))—bilingual `jieba` + identifier tokenization, OpenAI-compatible embedding client with circuit breaker and TTL/LRU cache, PostgreSQL `pgvector` + `tsvector` + `pg_trgm` RRF hybrid search with lexical fallback, `get_model_details`, two-tier RLS-injected `lookup_dimension_values` with rate limiting, and the unified `AgentToolService` backing FastAPI REST (`/api/v1/agent/tools/*`), FastMCP (`/mcp`), and `semantic-layer-mcp` stdio.

**Architecture:** All 5 Agent tools share one Pydantic-typed `AgentToolService` (`service/agent_service.py`) over narrow async storage/execution protocols (`SemanticAssetStore`, `EnumSampleStore`, `RateLimiter`, `WarehouseAdapterResolver`, `AuditSink`) plus `DomainIRCache`. REST adapters map `AgentServiceError` (`SelfHealingError` + `trace_id`) to HTTP status codes (`403`/`422`/`429`/`501`/`502`/`504`), while MCP tool wrappers raise FastMCP `ToolError` containing the JSON-serialized envelope (`isError=true`), preserving `SqlRedactionMiddleware` guarantees and keeping auth fields out of every LLM-facing schema.

**Tech Stack:** Python 3.12 · FastAPI · `mcp` (`FastMCP`) · Pydantic v2 · `httpx` · `jieba` · `psycopg` · `sqlglot` · pytest

---

### Task 1: Bilingual Tokenizer (`retrieval/tokenizer.py`) & Semantic Asset Card Builder (`retrieval/assets.py`)

**Files:**
- Create: `src/semantic_layer/retrieval/__init__.py`
- Create: `src/semantic_layer/retrieval/tokenizer.py`
- Create: `src/semantic_layer/retrieval/assets.py`
- Create: `tests/unit/test_tokenizer_and_assets.py`

**Step 1: Write failing tests (`tests/unit/test_tokenizer_and_assets.py`)**

Test:
- `tokenize_text("valid_gmv SalesOrder.totalAmount 有效成交额")` splits `_`, `.`, camelCase, runs `jieba.cut_for_search()` on CJK segments, and returns space-joined normalized lowercase tokens (`"valid"`, `"gmv"`, `"sales"`, `"order"`, `"total"`, `"amount"`, `"有效"`, `"成交"`, `"成交额"`, `"有效成交额"`).
- `tokenize_query(...)` handles empty/punctuation-only inputs cleanly without raising.
- `build_asset_cards(bundle, domain_ir)` generates cards for all 4 `asset_type`s (`entity`, `metric`, `glossary`, `verified_query`):
  - Entity cards omit `hidden=True` dimensions from both `search_text` / `tokenized_text` and `metadata_json`.
  - Metric cards include linked glossary `synonyms` matching `mapped_metrics`.
  - Cards never embed raw credentials, `rls_policies`, or `virtual_view` SQL.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_tokenizer_and_assets.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.retrieval'`

**Step 3: Implement `tokenizer.py` and `assets.py`**

- `tokenizer.py`: regex split on `_`, `.`, whitespace/punctuation, and camelCase transitions (`(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])`), `jieba.cut_for_search()` on segments matching `[\u4e00-\u9fff]+`, deduplicating adjacent identical tokens while preserving search recall.
- `assets.py`: frozen `SemanticAssetCard` dataclass/Pydantic model (`asset_type`, `asset_name`, `metadata_json`, `search_text`, `tokenized_text`) and deterministic `build_asset_cards(bundle: DomainBundle, domain_ir: DomainIR | None = None) -> list[SemanticAssetCard]`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_tokenizer_and_assets.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/retrieval/__init__.py src/semantic_layer/retrieval/tokenizer.py src/semantic_layer/retrieval/assets.py tests/unit/test_tokenizer_and_assets.py
git commit -m "feat: add bilingual jieba tokenizer and semantic asset card builder"
```

---

### Task 2: OpenAI-Compatible Embedding Client, Circuit Breaker & Cache (`retrieval/embeddings.py`)

**Files:**
- Modify: `src/semantic_layer/config.py` (add `embed_dim: int = Field(default=1024, ge=64, le=4096)`, `embed_cache_maxsize: int = 1024`, `embed_cache_ttl_sec: int = 300`, optional `search_w_vec: float = 0.6`, `search_w_bm25: float = 0.4`)
- Create: `src/semantic_layer/retrieval/embeddings.py`
- Create: `tests/unit/test_embeddings.py`

**Step 1: Write failing tests (`tests/unit/test_embeddings.py`)**

Test:
- Calls `POST {embed_base_url}/embeddings` with `{model, input}` and Bearer header when `embed_api_key` is configured, using an `httpx.MockTransport`.
- Validates returned vector length against `expected_dim` (raises `EmbeddingError` on mismatch or missing vector).
- Query embedding LRU+TTL cache returns cached vectors without hitting HTTP again within TTL and expires after TTL (injectable monotonic clock).
- Circuit breaker opens after `embed_circuit_fail_threshold` consecutive HTTP/timeout/validation failures, short-circuits subsequent requests without calling HTTP until `embed_circuit_reset_sec`, then enters half-open and closes on success.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_embeddings.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.retrieval.embeddings'`

**Step 3: Implement `embeddings.py` and config additions**

Implement `EmbeddingError`, `EmbeddingClient` (async `embed_query(text: str)` with cache + circuit breaker, and `embed_documents(texts: Sequence[str])` strict path without cache/fallback for publish-time indexing).

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_embeddings.py tests/unit/test_config.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/config.py src/semantic_layer/retrieval/embeddings.py tests/unit/test_embeddings.py
git commit -m "feat: add OpenAI-compatible embedding client with circuit breaker and cache"
```

---

### Task 3: Hybrid RRF Retrieval Engine & `SemanticAssetStore` (`retrieval/models.py`, `retrieval/search.py`)

**Files:**
- Create: `src/semantic_layer/retrieval/models.py` (shared Pydantic I/O models for all 5 Agent tools, strictly zero auth fields)
- Create: `src/semantic_layer/retrieval/search.py` (`SemanticAssetStore` protocol, `PostgresSemanticAssetStore` using `MetadataDB` + `pgvector`/`tsvector`/`pg_trgm`, `HybridSearchService`)
- Create: `tests/unit/test_hybrid_search.py`

**Step 1: Write failing tests (`tests/unit/test_hybrid_search.py`)**

Test:
- `HybridSearchService.search(...)` runs query embedding + `tokenize_text(query)` concurrently (`anyio.create_task_group`), merges candidate ranks with RRF (`w_vec/(60+rank_vec) + w_bm25/(60+rank_bm25)`), breaks ties deterministically, respects `asset_types` and `top_k` (`1..50`), and groups results by asset type (`entities`, `metrics`, `glossary`, `verified_queries`).
- When `EmbeddingClient.embed_query` raises `EmbeddingError` (timeout / 5xx / open circuit), degrades automatically to lexical mode (`query_embedding=None`) and returns `search_mode="lexical_fallback"`.
- Tenant scoping via `DomainIRCache` (`DomainIR.allowed_tenants`):
  - When `domain=None`, passes only tenant-visible `(domain, version_id)` pairs to the store; restricted domains never leak.
  - When `domain="restricted"` excludes `caller.tenant_id`, raises `403 TENANT_FORBIDDEN`.
- Verify `PostgresSemanticAssetStore` builds parameterized SQL combining `embedding <=> %s::vector`, `ts_rank_cd(tsv, ...)`, and `similarity(search_text, %s)` filtered by active `version_id = ANY(%s)`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_hybrid_search.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `retrieval/models.py` and `retrieval/search.py`**

Implement Pydantic request/response schemas (`SearchAssetsRequest/Response`, `GetModelDetailsRequest/Response`, `LookupDimensionValuesRequest/Response`, `ExecuteSemanticQueryResponse`, `ExplainQueryLineageResponse`, `AgentToolErrorPayload`), `SemanticAssetStore`, `PostgresSemanticAssetStore`, and `HybridSearchService`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_hybrid_search.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/retrieval/models.py src/semantic_layer/retrieval/search.py tests/unit/test_hybrid_search.py
git commit -m "feat: add hybrid RRF semantic search service and tool DTOs"
```

---

### Task 4: `ModelDetailsService`, `RateLimiter`, and Two-Tier `EnumLookupService`

**Files:**
- Create: `src/semantic_layer/retrieval/model_details.py`
- Create: `src/semantic_layer/retrieval/rate_limiter.py`
- Create: `src/semantic_layer/retrieval/enum_lookup.py`
- Create: `tests/unit/test_model_details_and_enum_lookup.py`

**Step 1: Write failing tests (`tests/unit/test_model_details_and_enum_lookup.py`)**

Test:
- `ModelDetailsService.get_details(...)`:
  - Returns `primary_key`, `default_time_dimension`, `partition` requirement & `max_range_days`, `caveats`, visible `dimensions` (omitting `hidden=True`, including small `enum_mapping` preview), `metrics`, and role-qualified relationship paths (`shipping_address.* -> address`).
  - Empty `entity_names`/`metric_names` returns bounded tenant-visible overview.
  - Explicit restricted `domain` raises `403 TENANT_FORBIDDEN`; unknown entity/metric raises `422 UNKNOWN_ENTITY` / `UNKNOWN_METRIC` with fuzzy suggestions.
- `InMemoryRateLimiter`:
  - Allows `10` requests per minute per `(tenant_id, datasource_id, user_id)`, rejects the 11th with `RateLimitExceeded(retry_after_sec=...)`, and refills cleanly over time (injectable monotonic clock).
- `EnumLookupService.lookup(...)`:
  - Rejects `hidden=True` dimensions (`UNKNOWN_DIMENSION`) and unauthorized domains (`403 TENANT_FORBIDDEN`).
  - Tier 1 searches `enum_mapping` + `EnumSampleStore` via exact/prefix + `jieba` token overlap + similarity, returning ranked `matches` without failing on multiple candidates.
  - Tier 2 (`allow_live_lookup=True` and `len(tier1) < limit`) checks rate limit (`429 RATE_LIMITED`), compiles `SELECT DISTINCT <col> FROM <table>|<vv_cte> WHERE (<entity_rls>) AND LOWER(CAST(<col> AS ...)) LIKE %s ESCAPE '\' LIMIT %s` with `%` / `_` / `\` escaped in `keyword`, injects `RLSInjector` predicates cleanly, and executes with `QueryExecutor(query_timeout_seconds=3.0)`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_model_details_and_enum_lookup.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `model_details.py`, `rate_limiter.py`, and `enum_lookup.py`**

Ensure `ASTGuard` validates the compiled Tier 2 query AST (confirm `Lower`, `Cast`, `Escape` are handled safely—add `Escape` to `_ALLOWED_NODE_NAMES` in `ast_guard.py` if SQLGlot uses `exp.Escape` for `LIKE ... ESCAPE '\\'`, or test against all 3 dialects!).

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_model_details_and_enum_lookup.py tests/unit/test_ast_guard.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/retrieval/model_details.py src/semantic_layer/retrieval/rate_limiter.py src/semantic_layer/retrieval/enum_lookup.py src/semantic_layer/compiler/ast_guard.py tests/unit/test_model_details_and_enum_lookup.py tests/unit/test_ast_guard.py
git commit -m "feat: implement get_model_details, token-bucket rate limiter, and two-tier enum lookup"
```

---

### Task 5: Unified `AgentToolService`, `execute_semantic_query`, `AuditSink`, & `explain_query_lineage`

**Files:**
- Create: `src/semantic_layer/service/__init__.py`
- Create: `src/semantic_layer/service/agent_service.py`
- Create: `tests/unit/test_agent_service.py`

**Step 1: Write failing tests (`tests/unit/test_agent_service.py`)**

Test:
- `AgentToolService.execute_semantic_query(dsl_dict, caller)`:
  - Resolves target domain (explicit `dsl.domain` or unique visible domain containing requested metrics; raises `403 TENANT_FORBIDDEN` on restricted domain, `422 UNKNOWN_DOMAIN` / `UNKNOWN_METRIC` if unresolved).
  - Runs `DSLValidator.validate`, `ComputeExecutor.run_sync(CompilerPipeline().compile, ...)` with `caller_context=caller`, and `QueryExecutor.execute(...)`.
  - When `dsl.dry_run=True`, skips warehouse execution (`rows=[]`, `row_count=0`, `execution_time_ms=0`) while still enforcing `PartitionGuard`, `RLSInjector`, and `ASTGuard`.
  - Formats `lineage_summary` (`datasource`, `applied_filters` including `[RLS] entity.col = '<redacted>'` without leaking claim values, `metric_definitions`, and `compiled_sql` omitted/masked when `caller.can_view_compiled_sql=False`).
  - Maps `DSLValidationError` -> `422`/`403` `AgentServiceError`, `QueryTimeoutError` -> `504 QUERY_TIMEOUT`, unexpected DB exceptions -> sanitized `502 WAREHOUSE_EXECUTION_ERROR` with `trace_id` and no raw credentials/SQL.
  - Emits redacted `AuditEvent` (best-effort; audit failure never fails query response) to `AuditSink`.
- `AgentToolService.explain_query_lineage(query_id, caller)` raises `AgentServiceError` (`501 FEATURE_NOT_AVAILABLE`, `retryable_by_agent=False`).

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_agent_service.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.service'`

**Step 3: Implement `src/semantic_layer/service/agent_service.py`**

Define `AuditEvent`, `AuditSink` protocol, `WarehouseAdapterResolver` protocol, `AgentServiceError`, and `AgentToolService` wrapping `HybridSearchService`, `ModelDetailsService`, `EnumLookupService`, `CompilerPipeline`, `QueryExecutor`, and `ComputeExecutor`.

**Step 4: Run tests and lint, then commit**

Run: `.venv/bin/pytest tests/unit/test_agent_service.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS

```bash
git add src/semantic_layer/service/__init__.py src/semantic_layer/service/agent_service.py tests/unit/test_agent_service.py
git commit -m "feat: add unified AgentToolService with execute_semantic_query, audit emission, and error mapping"
```

---

### Task 6: FastAPI REST Routes, FastMCP Tool Wiring, Lifespan Assembly & Parity Tests

**Files:**
- Modify: `src/semantic_layer/api/agent_router.py` (add `POST /api/v1/agent/tools/{search_semantic_assets,get_model_details,lookup_dimension_values,execute_semantic_query,explain_query_lineage}`)
- Modify: `src/semantic_layer/api/mcp_server.py` (wire all 5 `@mcp.tool()` handlers to `AgentToolService`, raising `mcp.server.fastmcp.exceptions.ToolError` with SQL-redacted JSON-serialized `SelfHealingError + trace_id` on `AgentServiceError`)
- Modify: `src/semantic_layer/main.py` (initialize `EmbeddingClient`, `SemanticAssetStore`, `RateLimiter`, `AgentToolService` in lifespan `app.state` and bind into `create_mcp_server(...)`)
- Modify: `src/semantic_layer/mcp_stdio.py` (wire local-mode stdio to `AgentToolService` when configured while keeping proxy HTTP forwarding identical)
- Create: `tests/unit/test_agent_api_parity.py` (and update `tests/unit/test_mcp_server.py` / `tests/unit/test_rest_auth.py` if needed)

**Step 1: Write failing tests (`tests/unit/test_agent_api_parity.py`)**

Test:
- Zero auth fields (`tenant_id`, `user_id`, `roles`, `org_scopes`) appear in OpenAPI schemas for `/api/v1/agent/tools/*` OR MCP `tools/list` schemas.
- All 5 REST endpoints authenticate via `require_caller_context` (401 unauthenticated), forward to `AgentToolService`, return matching status codes (`403`/`422`/`429`/`501`/`502`/`504`) with `SelfHealingError + trace_id` envelope, and redact `compiled_sql` when `can_view_compiled_sql=False`.
- All 5 MCP tools over `/mcp` Streamable HTTP invoke the same `AgentToolService`, return identical payloads on success, and raise `ToolError` (`isError=True`) with the exact JSON error envelope (and SQL redaction) on error.
- `mcp_stdio.py` proxy mode sends matching request payloads to `/api/v1/agent/tools/*` and local mode invokes `AgentToolService` directly with startup `CallerContext`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_agent_api_parity.py -v`
Expected: FAIL (currently stubbed `NotImplementedError` / missing REST routes)

**Step 3: Wire `agent_router.py`, `mcp_server.py`, `main.py`, and `mcp_stdio.py`**

Keep `agent_router.py` and `mcp_server.py` thin adapters over `AgentToolService`.

**Step 4: Run full unit test suite & lint, then commit**

Run: `.venv/bin/pytest tests/unit -v && .venv/bin/ruff check src/ tests/`
Expected: All unit tests PASS, ruff PASS

```bash
git add src/semantic_layer/api/agent_router.py src/semantic_layer/api/mcp_server.py src/semantic_layer/main.py src/semantic_layer/mcp_stdio.py tests/unit/test_agent_api_parity.py tests/unit/test_mcp_server.py tests/unit/test_rest_auth.py
git commit -m "feat: wire REST, FastMCP, and stdio agent tools to AgentToolService"
```
