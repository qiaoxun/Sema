# Retrieval, Enum Resolution, and Agent API Contracts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement Spec 05 end to end: tenant-scoped hybrid retrieval, enum resolution, model details, synchronous semantic query execution, asynchronous datasource/model operations, admin REST APIs, shared MCP/REST contracts, and redacted audit search.

**Architecture:** Add a Pydantic service layer beneath the existing REST and FastMCP adapters. Persist control-plane state, semantic assets, operations, and audit records in PostgreSQL through Alembic-managed schema and repository protocols. Keep the existing security guardrails and compiler/executor as the only query-compilation/execution path; use database-backed leases and rate buckets rather than introducing Redis or an external queue.

**Tech Stack:** Python 3.12, FastAPI, FastMCP 1.28, Pydantic v2, async PostgreSQL/psycopg, SQLAlchemy/Alembic migrations, pgvector, pg_trgm, SQLGlot, jieba, AnyIO, PyJWT/AES-GCM security boundaries, pytest, pytest-asyncio, Ruff.

---

## Implementation map

| Area | New or changed files | Responsibility |
| --- | --- | --- |
| Persistence | `alembic.ini`, `alembic/`, `src/semantic_layer/storage/repositories.py`, `tests/integration/test_metadata_schema.py` | Versioned PostgreSQL schema and typed repository protocols/implementations. |
| Retrieval | `src/semantic_layer/retrieval/{models,tokenizer,embeddings,assets,search,model_details,enum_lookup,rate_limiter}.py` | Search documents, embeddings, RRF search, model details, enum lookup, and throttling. |
| Operations | `src/semantic_layer/operations/{models,repository,worker,service}.py` | Durable crawl/publish operations, leases, cancellation, retries, and status. |
| Administration | `src/semantic_layer/admin/{models,datasources,crawler,models,audit,export}.py` | Datasource lifecycle, schema snapshots, model publish/export, and audit queries. |
| Agent services | `src/semantic_layer/services/{errors,agent_tools,audit}.py` | Shared tool orchestration, error envelope, query response, and audit event creation. |
| API adapters | `src/semantic_layer/api/{agent_router,admin_router,mcp_server}.py`, `src/semantic_layer/mcp_stdio.py`, `src/semantic_layer/main.py` | REST/MCP wiring, dependency injection, transport parity, and startup/shutdown. |
| Tests | `tests/unit/test_retrieval_*.py`, `tests/unit/test_operations.py`, `tests/unit/test_admin_*.py`, `tests/unit/test_agent_tools.py`, `tests/integration/*` | TDD coverage for each boundary and service integration. |

---

### Task 1: Add the metadata schema and repository seams

**Files:**
- Create: `alembic.ini`
- Create: `alembic/env.py`
- Create: `alembic/script.py.mako`
- Create: `alembic/versions/0001_retrieval_control_plane.py`
- Modify: `pyproject.toml`
- Create: `src/semantic_layer/storage/repositories.py`
- Create: `src/semantic_layer/storage/schema.py`
- Create: `tests/unit/test_storage_schema.py`
- Create: `tests/integration/test_metadata_schema.py`

- [ ] **Step 1: Add migration dependencies and write schema tests first**

Add `alembic>=1.14.0` and `sqlalchemy>=2.0.0` to the development dependencies. Add unit assertions for migration SQL/table metadata covering:

```python

def test_required_control_plane_tables_are_declared() -> None:
    assert set(TABLE_NAMES) >= {
        "datasources",
        "datasource_credentials",
        "schema_snapshots",
        "domains",
        "model_versions",
        "semantic_assets",
        "enum_sample_cache",
        "operations",
        "query_audit_logs",
    }


def test_metadata_schema_requires_tenant_scoping() -> None:
    assert "tenant_id" in TABLE_COLUMNS["datasources"]
    assert "tenant_id" in TABLE_COLUMNS["domains"]
    assert "tenant_id" in TABLE_COLUMNS["query_audit_logs"]
```

Run: `pytest tests/unit/test_storage_schema.py -q`
Expected: FAIL because migration metadata and constants do not exist.

- [ ] **Step 2: Implement Alembic bootstrap and the first migration**

Create a migration that:

1. Executes `CREATE EXTENSION IF NOT EXISTS vector` and `CREATE EXTENSION IF NOT EXISTS pg_trgm`.
2. Creates tenant-scoped `datasources`, versioned `datasource_credentials`, immutable `schema_snapshots`, `domains`, `model_versions`, `semantic_assets`, `enum_sample_cache`, `operations`, and partition-ready `query_audit_logs` tables.
3. Creates the required GIN trigram/TSVector indexes and the HNSW vector index using the deployment embedding dimension.
4. Adds uniqueness constraints for `(tenant_id, name)`, `(domain_id, version_num)`, and operation idempotency `(tenant_id, idempotency_key, request_hash)`.
5. Adds indexes for active-version retrieval, tenant audit pagination, operation leases, and enum lookup.
6. Fails migration if extensions cannot be created; do not catch and suppress extension permission errors.

Use `alembic upgrade head` and `alembic downgrade base` in the integration test fixture. Keep the vector dimension in one migration setting and reject incompatible runtime embedding configuration at startup.

- [ ] **Step 3: Define repository protocols and immutable records**

In `storage/repositories.py`, define typed protocols for datasource, credential, schema snapshot, domain/model version, semantic asset, enum cache, operation, and audit repositories. Methods must accept `tenant_id` explicitly for every tenant-scoped lookup. Implement PostgreSQL adapters using parameterized SQL and return frozen dataclasses from `storage/schema.py`.

- [ ] **Step 4: Run unit and migration tests**

Run:

```bash
pytest tests/unit/test_storage_schema.py tests/integration/test_metadata_schema.py -q
```

Expected: unit tests pass; integration tests pass with a configured PostgreSQL URL or skip only when the URL/required extension is absent. Authentication, permission, malformed URL, or missing-extension errors must fail.

- [ ] **Step 5: Commit**

```bash
git add alembic.ini alembic pyproject.toml src/semantic_layer/storage tests/unit/test_storage_schema.py tests/integration/test_metadata_schema.py
git commit -m "feat: add retrieval control-plane schema"
```

---

### Task 2: Define shared API models, error envelopes, and limits

**Files:**
- Create: `src/semantic_layer/services/errors.py`
- Create: `src/semantic_layer/retrieval/models.py`
- Create: `src/semantic_layer/operations/models.py`
- Create: `src/semantic_layer/admin/models.py`
- Create: `tests/unit/test_agent_contracts.py`
- Modify: `src/semantic_layer/compiler/errors.py` or the existing error module where `SelfHealingError` is defined

- [ ] **Step 1: Write contract tests first**

Cover exact validation and serialization for:

```python

def test_search_request_defaults_and_caps() -> None:
    request = SearchSemanticAssetsRequest(query="华东区 gmv")
    assert request.top_k == 5
    with pytest.raises(ValidationError):
        SearchSemanticAssetsRequest(query="x", top_k=51)


def test_agent_error_has_stable_fields() -> None:
    error = AgentError(
        error_code="UNKNOWN_METRIC",
        http_status=422,
        retryable_by_agent=True,
        message="Metric not found",
        details={"candidates": ["valid_gmv"]},
        suggested_fix="Use valid_gmv",
        trace_id="tr_1",
    )
    assert set(error.model_dump()) == {
        "error_code", "http_status", "retryable_by_agent",
        "message", "details", "suggested_fix", "trace_id",
    }
```

Also test decimal string serialization, 64 KiB response limits, operation status values, cursor validation, and idempotency-key request hashes.

- [ ] **Step 2: Implement the shared DTOs**

Define Pydantic models for search requests/results, model details, enum lookup/matches, semantic query response, lineage summary, operation create/status/cancel, datasource requests, crawl requests, model validate/publish/export, audit filters/page, and `AgentError`.

Enforce:

- `top_k` default 5/max 50.
- Enum `limit` default 10/max 100.
- Audit page size default 50/max 100.
- Non-empty query/entity/dimension values and safe name character rules.
- No auth fields in tool request models.
- Decimal values represented as strings in response rows.
- `FEATURE_NOT_AVAILABLE` as a non-retryable 501 error.

- [ ] **Step 3: Map existing compiler/executor failures**

Add one mapping function:

```python

def agent_error_from_exception(exc: Exception, trace_id: str) -> AgentError:
    """Map known security/compiler/executor failures without leaking internals."""
```

Map existing codes to the Spec 05 catalog, preserve `MISSING_PARTITION_FILTER`, `PARTITION_RANGE_EXCEEDED`, `RLS_CONTEXT_MISSING`, `AST_SECURITY_VIOLATION`, and `QUERY_TIMEOUT`, and sanitize all database/provider exceptions to `WAREHOUSE_EXECUTION_ERROR`.

- [ ] **Step 4: Run contract tests**

Run: `pytest tests/unit/test_agent_contracts.py -q`
Expected: PASS with all boundary validation and error mapping tests green.

- [ ] **Step 5: Commit**

```bash
git add src/semantic_layer/services/errors.py src/semantic_layer/retrieval/models.py src/semantic_layer/operations/models.py src/semantic_layer/admin/models.py src/semantic_layer/compiler tests/unit/test_agent_contracts.py
git commit -m "feat: define retrieval API contracts"
```

---

### Task 3: Implement tokenizer, embeddings, semantic asset construction, and hybrid search

**Files:**
- Create: `src/semantic_layer/retrieval/tokenizer.py`
- Create: `src/semantic_layer/retrieval/embeddings.py`
- Create: `src/semantic_layer/retrieval/assets.py`
- Create: `src/semantic_layer/retrieval/search.py`
- Modify: `src/semantic_layer/config.py`
- Modify: `src/semantic_layer/observability.py`
- Create: `tests/unit/test_retrieval_tokenizer.py`
- Create: `tests/unit/test_retrieval_embeddings.py`
- Create: `tests/unit/test_retrieval_assets.py`
- Create: `tests/unit/test_retrieval_search.py`

- [ ] **Step 1: Write tokenizer and embedding-client tests first**

Test identifier splitting, Chinese segmentation, stable whitespace normalization, private endpoint validation, cloud opt-in, malformed provider responses, dimension mismatch, bounded retry classification, and query cache eviction.

```python

def test_tokenizer_splits_identifiers_and_chinese() -> None:
    assert tokenize_search_text("valid_gmv 有效成交额 SalesOrder") == (
        "valid gmv 有效 成交 成交额 有效成交额 sales order"
    )


def test_embedding_dimension_mismatch_is_permanent() -> None:
    with pytest.raises(EmbeddingProviderError) as exc:
        validate_embedding([0.1, 0.2], expected_dimension=1024)
    assert exc.value.retryable is False
```

- [ ] **Step 2: Implement deterministic tokenization**

Implement `tokenize_search_text(text: str) -> str` using Unicode-aware identifier splitting, `jieba.cut_for_search()` on Chinese segments, lowercased ASCII identifiers, and stable deduplication only where it does not remove meaningful repeated Chinese tokens. Preserve original text outside the tokenized column.

- [ ] **Step 3: Implement the OpenAI-compatible embedding client**

Implement an async HTTP client with:

- `POST {base_url}/embeddings` and configurable model/API header.
- TLS-required endpoint validation except explicit local-development override.
- Connect/read timeout below the retrieval deadline.
- Bounded exponential retry only for 429/5xx/network resets.
- Exact vector dimension validation.
- No query text, authorization headers, or provider response bodies in logs.
- Bounded in-memory TTL/LRU query cache keyed by normalized query + model identity + dimension, not tenant.

- [ ] **Step 4: Build asset cards**

Implement deterministic `build_semantic_assets(bundle, ir, version_id)` for entity, metric, glossary, and verified-query cards. Include the fields required by Spec 05, omit sensitive fields and raw enum values, generate tokenized text, and leave embedding assignment to the indexing service.

- [ ] **Step 5: Implement RRF search**

Implement `HybridSearchService.search(caller, request)` with one parameterized SQL query that:

1. Filters by caller tenant and active published version IDs.
2. Gets `4 * top_k` vector and lexical candidates.
3. Uses `ts_rank_cd` over `tsv` and bounded trigram similarity for short/exact terms.
4. Fuses ranks with `0.6/(60+rank_vec) + 0.4/(60+rank_lexical)`.
5. Applies asset-type filters and domain filters.
6. Deduplicates and orders by score, type priority, normalized name, and immutable ID.
7. Returns a total of at most `top_k` results.
8. Falls back to lexical/trigram search when query embedding fails within the deadline and marks `search_mode="lexical_fallback"`.

- [ ] **Step 6: Run focused tests and lint**

Run:

```bash
pytest tests/unit/test_retrieval_tokenizer.py tests/unit/test_retrieval_embeddings.py tests/unit/test_retrieval_assets.py tests/unit/test_retrieval_search.py -q
ruff check src/semantic_layer/retrieval src/semantic_layer/config.py
```

Expected: all tests pass and Ruff reports no findings.

- [ ] **Step 7: Commit**

```bash
git add src/semantic_layer/retrieval src/semantic_layer/config.py src/semantic_layer/observability.py tests/unit/test_retrieval_*.py
git commit -m "feat: add hybrid semantic retrieval"
```

---

### Task 4: Implement model details, enum lookup, and distributed rate limiting

**Files:**
- Create: `src/semantic_layer/retrieval/model_details.py`
- Create: `src/semantic_layer/retrieval/enum_lookup.py`
- Create: `src/semantic_layer/retrieval/rate_limiter.py`
- Create: `tests/unit/test_model_details.py`
- Create: `tests/unit/test_enum_lookup.py`
- Create: `tests/unit/test_rate_limiter.py`

- [ ] **Step 1: Write failing model-detail and enum tests**

Cover empty-selection overview, bounded entity/metric selection, tenant filtering, role-qualified direct/multi-hop paths, hidden/sensitive fields, enum preview suppression, exact/prefix/token/similarity matching, ambiguity within `0.02`, dictionary precedence, live-lookup capability checks, escaped wildcard keywords, and live timeout mapping.

- [ ] **Step 2: Implement bounded model details**

Implement `ModelDetailsService.get_details(caller, request)` using immutable active `DomainIR` snapshots. Return domain/version, entity metadata, dimensions, metrics, partition requirements, caveats, and shortest safe relationship paths. Enforce a configured path depth and response-byte budget. For empty selections return a capped overview.

- [ ] **Step 3: Implement dictionary and sample-cache matching**

Normalize case-insensitively, score exact physical code/alias above prefix, token overlap, and Levenshtein/trigram similarity, then return candidates or `AMBIGUOUS_ENUM_ALIAS`. Do not return sensitive values. Include `source="dictionary"` or `source="sample_cache"`.

- [ ] **Step 4: Implement capability-gated live lookup**

Compile a dialect-aware, read-only distinct-value query through a narrow adapter. Escape `\\`, `%`, and `_`; bind the wildcard keyword and limit; require `dimension.allow_live_lookup` and `caller.can_live_lookup_dimensions`; apply mandatory RLS; use a three-second timeout and the per-tenant/datasource/user token bucket.

- [ ] **Step 5: Implement PostgreSQL token buckets**

Use an atomic upsert/update statement with bucket capacity, refill rate, and `next_refill_at`. Return retry-after seconds and expose a bounded cleanup method for idle buckets. Do not use process-local counters as the authority.

- [ ] **Step 6: Run focused tests**

Run: `pytest tests/unit/test_model_details.py tests/unit/test_enum_lookup.py tests/unit/test_rate_limiter.py -q`
Expected: PASS, including concurrent bucket-consumption tests.

- [ ] **Step 7: Commit**

```bash
git add src/semantic_layer/retrieval/model_details.py src/semantic_layer/retrieval/enum_lookup.py src/semantic_layer/retrieval/rate_limiter.py tests/unit/test_model_details.py tests/unit/test_enum_lookup.py tests/unit/test_rate_limiter.py
git commit -m "feat: add model details and enum lookup"
```

---

### Task 5: Implement durable asynchronous operations and model publish indexing

**Files:**
- Create: `src/semantic_layer/operations/repository.py`
- Create: `src/semantic_layer/operations/worker.py`
- Create: `src/semantic_layer/operations/service.py`
- Create: `src/semantic_layer/admin/models.py`
- Create: `src/semantic_layer/admin/export.py`
- Create: `tests/unit/test_operations.py`
- Create: `tests/unit/test_model_publish.py`
- Create: `tests/unit/test_model_export.py`

- [ ] **Step 1: Write operation state-machine tests**

Test queued → running → succeeded/failed/cancelled transitions, lease claim with expiry, lease renewal, reclaim after worker death, same-key replay, different-payload conflict, cancellation cleanup, retryable versus permanent failures, and advisory-lock serialization.

- [ ] **Step 2: Implement operation repository and service**

Implement database-backed creation, claim, renew, complete, fail, cancel, and status methods. Every query includes tenant authorization. Persist request hash and result reference. Use `SELECT ... FOR UPDATE SKIP LOCKED` to claim work and a lease timestamp to recover abandoned jobs.

- [ ] **Step 3: Implement bounded worker**

Create a startup-managed worker with bounded concurrency. Dispatch `crawl` and `publish` kinds, retry only network/429/5xx/connection-reset classes with exponential backoff, and mark permanent failures immediately. On cancellation or failure, remove unactivated assets and preserve the active version.

- [ ] **Step 4: Implement publish preflight and index activation**

Implement synchronous bundle validation, dependency-version pinning, tenant/domain checks, checksum calculation, optional `If-Match` validation, and idempotency handling. Worker steps must be:

```text
claim operation
acquire tenant/domain advisory lock
persist immutable model version
build asset cards
batch embeddings and validate dimension/model identity
insert complete versioned semantic assets
atomically set domains.published_version_id
complete operation
```

Never expose an incomplete version through retrieval.

- [ ] **Step 5: Implement deterministic export**

Export canonical YAML with stable key ordering, stable asset ordering, published-version metadata, no credentials/internal IDs, and an ETag equal to the model checksum. Add `Content-Disposition` and `application/yaml` response metadata in the route adapter later.

- [ ] **Step 6: Run focused tests**

Run: `pytest tests/unit/test_operations.py tests/unit/test_model_publish.py tests/unit/test_model_export.py -q`
Expected: PASS with concurrent publish and worker-recovery tests.

- [ ] **Step 7: Commit**

```bash
git add src/semantic_layer/operations src/semantic_layer/admin/models.py src/semantic_layer/admin/export.py tests/unit/test_operations.py tests/unit/test_model_publish.py tests/unit/test_model_export.py
 git commit -m "feat: add durable model publish operations"
```

---

### Task 6: Implement datasource lifecycle and atomic schema crawling

**Files:**
- Create: `src/semantic_layer/admin/datasources.py`
- Create: `src/semantic_layer/admin/crawler.py`
- Create: `src/semantic_layer/execution/pools.py`
- Modify: `src/semantic_layer/execution/executor.py`
- Create: `tests/unit/test_datasource_admin.py`
- Create: `tests/unit/test_schema_crawler.py`
- Create: `tests/integration/test_schema_crawler.py`

- [ ] **Step 1: Write datasource and crawler tests first**

Test structured request validation, AES-GCM credential version activation, read-only probe failure behavior, tenant/platform-admin scope, schema allowlists, hard table/column/time bounds, PostgreSQL/MySQL/Doris catalog query selection, atomic snapshot replacement, and idempotent retries.

- [ ] **Step 2: Implement datasource service**

Create server-generated UUID resources. Store non-secret connection settings separately from encrypted credential material. On update, create a new credential version, run the existing read-only privilege checker and connectivity test within five seconds, then atomically activate the version. Never return ciphertext or plaintext.

- [ ] **Step 3: Implement isolated datasource pools**

Add a per-datasource/config-hash pool manager with min size 1, max size 16, acquire timeout 3 seconds, and a reserved control connection for cancellation. Drain old pools after credential rotation. Keep metadata DB pools separate.

- [ ] **Step 4: Implement catalog crawlers**

Implement dialect-specific schema-level catalog queries from `docs/spec/06-storage-ops.md`. Apply optional schema allowlists and hard bounds. Write a complete immutable snapshot in one metadata transaction; only switch the current snapshot pointer after the entire crawl succeeds. Do not sample warehouse values during ordinary crawls.

- [ ] **Step 5: Wire crawl operations**

Create a `crawl` operation with `202 Accepted`, operation status/result references, cancellation, lease recovery, and audit event. A partial crawl must never become current.

- [ ] **Step 6: Run unit and configured integration tests**

Run:

```bash
pytest tests/unit/test_datasource_admin.py tests/unit/test_schema_crawler.py -q
pytest -m integration tests/integration/test_schema_crawler.py -q
```

Expected: unit tests pass; integration tests skip only for absent optional datasource URLs/drivers and fail on malformed configured services.

- [ ] **Step 7: Commit**

```bash
git add src/semantic_layer/admin/datasources.py src/semantic_layer/admin/crawler.py src/semantic_layer/execution/pools.py src/semantic_layer/execution/executor.py tests/unit/test_datasource_admin.py tests/unit/test_schema_crawler.py tests/integration/test_schema_crawler.py
git commit -m "feat: add datasource and schema crawl operations"
```

---

### Task 7: Implement audit events, retention, and cursor search

**Files:**
- Create: `src/semantic_layer/services/audit.py`
- Create: `src/semantic_layer/admin/audit.py`
- Create: `tests/unit/test_audit_service.py`
- Create: `tests/unit/test_audit_search.py`
- Create: `tests/integration/test_audit_repository.py`
- Modify: `src/semantic_layer/observability.py`

- [ ] **Step 1: Write audit tests first**

Test redaction of DSL tenant IDs, claims, sensitive filter values, credentials, SQL, and provider messages; bounded queue overflow metrics; batch flush; 90-day retention cutoff; stable cursor ordering; tenant/platform-admin visibility; and page-size limits.

- [ ] **Step 2: Implement immutable audit events and redaction**

Define `AuditEvent` with query/trace IDs, tenant/user, tool, domain, datasource, normalized redacted request, status, error code, timing, row count, and truncation state. Reuse `redact_sql_response` for SQL fields and add structured literal/claim redaction before persistence.

- [ ] **Step 3: Implement bounded writer and retention**

Use a bounded async queue, batches of at most 100 or 250 ms, graceful shutdown draining, metrics on enqueue/flush/drop failure, and a bounded retention method. Audit failure must not fail a successful read-only query, but must never be silently swallowed.

- [ ] **Step 4: Implement cursor search**

Order by `(created_at DESC, query_id DESC)`, encode an opaque cursor containing the last tuple, apply tenant/user/status/time/query filters before pagination, cap page size at 100, and redact compiled SQL unless capability permits it.

- [ ] **Step 5: Run tests and commit**

Run: `pytest tests/unit/test_audit_service.py tests/unit/test_audit_search.py tests/integration/test_audit_repository.py -q`

```bash
git add src/semantic_layer/services/audit.py src/semantic_layer/admin/audit.py src/semantic_layer/observability.py tests/unit/test_audit_service.py tests/unit/test_audit_search.py tests/integration/test_audit_repository.py
git commit -m "feat: add redacted query audit lifecycle"
```

---

### Task 8: Implement the shared agent-tool service and query response envelope

**Files:**
- Create: `src/semantic_layer/services/agent_tools.py`
- Create: `src/semantic_layer/services/dependencies.py`
- Create: `tests/unit/test_agent_tools.py`
- Create: `tests/unit/test_query_response.py`
- Modify: `src/semantic_layer/execution/formatter.py` only where needed for decimal-string output

- [ ] **Step 1: Write service orchestration tests**

Mock repository/service protocols and test search, model details, enum lookup, execute, and reserved lineage behavior. Assert caller context is required, tenant filters are server-derived, query/trace IDs are returned, lineage SQL is redacted at response boundaries, and audit events are submitted for success and failure.

- [ ] **Step 2: Implement dependency container**

Define an immutable application service container containing metadata repositories, IR cache, embedding client, retrieval services, operation service, audit writer, compiler pipeline, and query executor. Use FastAPI/MCP adapters only to retrieve this container from application state.

- [ ] **Step 3: Implement agent-tool methods**

Implement:

```python
async def search_semantic_assets(caller, request) -> SearchResponse: ...
async def get_model_details(caller, request) -> ModelDetailsResponse: ...
async def lookup_dimension_values(caller, request) -> EnumLookupResponse: ...
async def execute_semantic_query(caller, request) -> SemanticQueryResponse: ...
async def explain_query_lineage(caller, request) -> NoReturn: ...
```

The execute method must call `CompilerPipeline`, `QueryExecutor`, and `ResultFormatter`, convert Decimal/date/time/UUID/bytes using existing policies, create a lineage summary from compiled metadata, and submit a redacted audit event.

- [ ] **Step 4: Implement operation/admin service dispatch hooks**

Expose typed methods for admin routes to create datasource, test/update credentials, create crawl/publish operations, validate bundles, export versions, seed enum samples, query audit, get operation status, and cancel operations.

- [ ] **Step 5: Run focused tests and commit**

Run: `pytest tests/unit/test_agent_tools.py tests/unit/test_query_response.py -q`

```bash
git add src/semantic_layer/services src/semantic_layer/execution/formatter.py tests/unit/test_agent_tools.py tests/unit/test_query_response.py
git commit -m "feat: add shared agent tool services"
```

---

### Task 9: Wire REST, MCP, stdio, startup, and authorization

**Files:**
- Modify: `src/semantic_layer/api/agent_router.py`
- Modify: `src/semantic_layer/api/admin_router.py`
- Modify: `src/semantic_layer/api/mcp_server.py`
- Modify: `src/semantic_layer/mcp_stdio.py`
- Modify: `src/semantic_layer/main.py`
- Modify: `src/semantic_layer/config.py`
- Create: `tests/unit/test_agent_router.py`
- Create: `tests/unit/test_admin_router.py`
- Modify: `tests/unit/test_mcp_server.py`
- Modify: `tests/unit/test_mcp_stdio.py`

- [ ] **Step 1: Write route and MCP parity tests first**

Test every REST tool and MCP tool against the same request/response model, no auth fields in generated schemas, authenticated caller propagation, exact role/capability checks, 401/403/422/429/501/502/504 mappings, SQL redaction, and trace IDs.

- [ ] **Step 2: Implement agent REST routes**

Add POST routes under `/api/v1/agent/tools/*`. Each route depends on `require_caller_context`, resolves the shared service container, catches known exceptions through `agent_error_from_exception`, and returns the correct status code. Use `Idempotency-Key` only for mutations.

- [ ] **Step 3: Implement admin REST routes**

Add datasource create/update/test, datasource crawl, model validate/publish/export, enum sample seed, operation status/cancel, and cursor audit search. Enforce exact configured admin/publisher roles and `platform_admin` cross-tenant capability. Return 202 for crawl/publish, 409 for idempotency/version conflicts, and stable ETags for exports.

- [ ] **Step 4: Replace MCP `NotImplementedError` handlers**

Keep existing transport security/auth middleware. Each tool calls the shared service container under the current `CallerContext`. Register `explain_query_lineage` but translate its reserved error to MCP error content with `FEATURE_NOT_AVAILABLE`.

- [ ] **Step 5: Keep stdio local/proxy behavior identical**

Local mode calls the in-process service-backed MCP server. Proxy mode forwards to REST with its existing authenticated HTTPS path. Ensure tool schemas and serialized errors are identical in both modes.

- [ ] **Step 6: Wire startup/shutdown**

In `main.py`, initialize metadata repositories, embedding client, service container, operation workers, audit writer, and pool manager during lifespan. Start workers only after metadata readiness. Drain audit and stop workers/pools on shutdown. Ensure `.env` transport security is loaded before FastMCP construction.

- [ ] **Step 7: Run API tests and commit**

Run:

```bash
pytest tests/unit/test_agent_router.py tests/unit/test_admin_router.py tests/unit/test_mcp_server.py tests/unit/test_mcp_stdio.py -q
```

```bash
git add src/semantic_layer/api src/semantic_layer/mcp_stdio.py src/semantic_layer/main.py src/semantic_layer/config.py tests/unit/test_agent_router.py tests/unit/test_admin_router.py tests/unit/test_mcp_server.py tests/unit/test_mcp_stdio.py
git commit -m "feat: expose retrieval and admin APIs"
```

---

### Task 10: Add end-to-end integration coverage and verify the full release

**Files:**
- Create: `tests/integration/test_retrieval_workflow.py`
- Create: `tests/integration/test_publish_operations.py`
- Create: `tests/integration/test_agent_api.py`
- Modify: `tests/integration/conftest.py`
- Modify: `docker/Dockerfile` only if migration/runtime dependencies require it
- Modify: `README.md` or deployment documentation with migration/startup requirements

- [ ] **Step 1: Add configured-service fixtures**

Provide explicit environment variables for metadata PostgreSQL, embedding endpoint, PostgreSQL/MySQL/Doris warehouses, and optional external provider mode. Fixtures must skip only for absent optional URLs or unavailable optional drivers. Authentication failures, permission errors, missing extensions, malformed DSNs, and failed migrations must fail.

- [ ] **Step 2: Test the progressive workflow**

Against PostgreSQL metadata storage:

1. Publish a tenant-scoped bundle and wait for operation success.
2. Search Chinese and identifier queries.
3. Fetch empty-selection and selected model details.
4. Resolve dictionary aliases and capability-gated live values.
5. Execute a partition-bounded semantic query through the existing compiler/executor.
6. Assert decimal strings, truncation metadata, trace/query IDs, RLS lineage, and redacted SQL.
7. Invoke reserved lineage and assert `FEATURE_NOT_AVAILABLE`.

- [ ] **Step 3: Test concurrency and failure recovery**

Run competing publishes, expired worker leases, cancellation during embedding, embedding dimension mismatch, lexical fallback, audit queue overflow, rate-limit contention across worker instances, stale `If-Match`, and idempotency replay.

- [ ] **Step 4: Run the complete verification suite**

Run:

```bash
pytest -q
pytest --cov=src --cov-report=term-missing
ruff check src tests
python -m compileall src
bandit -r src
```

Run migration verification with a disposable PostgreSQL 16+ `pgvector`/`pg_trgm` service:

```bash
alembic upgrade head
alembic downgrade base
alembic upgrade head
```

Build the container with `docker build -f docker/Dockerfile .`.

Expected: all configured tests pass, optional integrations skip explicitly, changed-code coverage is at least 80%, Ruff/compile/security checks pass, and no SQL/secret leakage is found in response or audit tests.

- [ ] **Step 5: Update documentation**

Document required PostgreSQL extensions, Alembic upgrade procedure, embedding settings and cloud opt-in, operation polling/cancellation, datasource environment variables, supported warehouse dialects, and explicit integration-test skip variables.

- [ ] **Step 6: Commit verification and documentation**

```bash
git add tests/integration README.md docker/Dockerfile
 git commit -m "test: verify retrieval API workflows"
```

---

## Plan self-review

- Spec section 1 is covered by Tasks 1 and 3: semantic asset cards, tokenization, embeddings, pgvector/tsvector/trigram indexes, RRF, active-version filtering, domain filtering, caps, caching, and fallback.
- Spec section 2 is covered by Tasks 1 and 4: enum mappings/sample cache, deterministic matching, live lookup gates, rate limits, RLS, escaping, and timeout.
- Spec section 3 is covered by Tasks 2, 8, and 9: all five contracts, shared Pydantic models, MCP/REST parity, query response, and reserved lineage.
- Spec section 4 is covered by Tasks 1, 5, 6, 7, and 9: datasource lifecycle, test/probe, crawl, validate/publish/export, audit search, operations, and authorization.
- Spec section 5 is covered by Task 2 and all adapters: stable self-healing errors and mappings for compiler/executor failures.
- Security guardrails from Spec 04 remain active through Tasks 8 and 9; no service bypasses the existing `CallerContext`, RLS injector, AST guard, partition guard, result formatter, SQL redaction, or cancellation path.
- No live JWKS, ClickHouse, external queue, Redis, automatic warehouse sampling, async query jobs, or full lineage implementation is introduced.
- The plan uses no placeholder implementation steps; every task names files, tests, commands, and expected behavior.
