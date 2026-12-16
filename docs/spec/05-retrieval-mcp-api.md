# 05 — Hybrid Retrieval, Enum Resolution & Agent API Contracts

## 1. Hybrid Semantic Search (`search_semantic_assets`)

Designed to recall the minimal relevant subset of entities, metrics, glossary terms, and verified queries within **P95 ≤ 500 ms** using **PostgreSQL (`pgvector` + `tsvector`)** with zero external search cluster dependencies.

### 1.1 Document Construction & Bilingual Tokenization

On model publish (`FR-201`), each asset is serialized into a structured search document:
* **Entity card:** `name`, `display_name`, `description`, `caveats`, top dimension names/descriptions.
* **Metric card:** `name`, `display_name`, `type`, `entity`, `description`, `unit`, linked glossary `synonyms`.
* **Glossary card:** `term`, `synonyms`, `definition`, `mapped_metrics`.
* **Verified Query card:** `question`, referenced `metrics`, `dimensions`.

**Python Tokenization (`tokenizer.py`):**
PostgreSQL's built-in `simple` text search config splits only on whitespace and misses unspaced Chinese phrases. Before writing `tokenized_text` into PostgreSQL `tsvector`:
1. Split identifiers on `_`, `.`, and camelCase boundaries (`valid_gmv` → `valid gmv`, `SalesOrder` → `sales order`).
2. Run `jieba.cut_for_search()` on Chinese segments (`有效成交额` → `有效 成交 成交额 有效成交额`).
3. Store the space-joined normalized tokens in `semantic_assets.tsv` using `to_tsvector('simple', tokenized_text)` indexed by **GIN**.

### 1.2 Pluggable Embeddings & RRF Fusion Query

* **Embedding Client (`embeddings.py`):** OpenAI-compatible HTTP client (`POST {base_url}/embeddings`) supporting private on-prem inference servers (e.g., BGE-M3 / Qwen3-Embedding via vLLM, TEI, or Ollama) as well as cloud providers. Vector dimension is configurable (default `1024`), indexed with **pgvector HNSW** (`vector_cosine_ops`, `m=16`, `ef_construction=64`). Protected by `embed_timeout_ms` (default `250` ms) and a circuit breaker (`embed_circuit_fail_threshold`, `embed_circuit_reset_sec`).
* **Query Path:**
  1. Compute query embedding (cached in an in-memory TTL/LRU cache for repeated phrases) and Python `jieba` query tokens in parallel.
  2. **Query-Time Lexical Fallback:** If embedding generation fails, times out, returns mismatched vector dimensions, or the circuit breaker is open during `search_semantic_assets`, fall back automatically to lexical-only search (`tsvector` + `pg_trgm`) and return `search_mode: "lexical_fallback"` (keeping publish-time indexing strict).
  3. Run a single PostgreSQL query over `SemanticAssetStore` combining Top-`4*top_k` vector candidates + Top-`4*top_k` `ts_rank_cd` BM25-like candidates (plus `pg_trgm` `similarity` fallback for short code/exact terms) and fuse ranks via **Reciprocal Rank Fusion (RRF)** (`w_vec=0.6`, `w_bm25=0.4`, `k=60`):
     $$\text{RRF}(d) = \frac{w_{\text{vec}}}{60 + \text{rank}_{\text{vec}}(d)} + \frac{w_{\text{bm25}}}{60 + \text{rank}_{\text{bm25}}(d)}$$
  4. Filter strictly by active `published_version_id` and tenant-visible domains (`DomainIR.allowed_tenants`): omit restricted domains when `domain` is null, and raise **403 `TENANT_FORBIDDEN`** if an explicit restricted `domain` is requested. Exclude `hidden: true` dimensions from Entity cards. Bound `top_k` (`1..50`, default `5`).

---

## 2. Two-Tier Enum Value Lookup (`lookup_dimension_values`)

Solves spoken-language-to-code mismatch (`"华东区"` → `"EAST_CHINA"`) without overloading production warehouses:

1. **Tier 1 — Metadata Dictionary & Sample Cache (Default):**
   * Reject `hidden: true` dimensions (`UNKNOWN_DIMENSION`) and unauthorized domains (`403 TENANT_FORBIDDEN`).
   * Search the dimension's YAML `enum_mapping` (both physical codes and alias lists) and any cached samples (`EnumSampleStore`, populated by V1.1 `FR-103` or manual seed).
   * Match using deterministic exact/prefix match + `jieba` token overlap + similarity scoring. Return ranked `matches` cleanly (ambiguity raises `AMBIGUOUS_ENUM_ALIAS` only during query validation in `execute_semantic_query`, not during discovery). Bound `limit` (`1..100`, default `10`).
   * If `limit` matches are found (or `allow_live_lookup` is `false`), return immediately (`source: "dictionary"` / `"sample_cache"`).
2. **Tier 2 — Opt-In Live Warehouse Passthrough:**
   * Triggered **only** when `dimension.allow_live_lookup: true` in YAML and Tier 1 returns fewer than `limit` matches.
   * Protected by an async `RateLimiter` protocol (in-memory per-`(tenant_id, datasource_id, user_id)` token bucket at `10` req/min in Spec 05, with PostgreSQL-backed implementation wired in Spec 06) returning **429 `RATE_LIMITED`** with `Retry-After` on exhaustion, and a strict **3-second** `QueryExecutor` timeout.
   * **Mandatory RLS Injection (`FR-402`):** Compiles `SELECT DISTINCT <col> FROM <table>|<vv_cte> WHERE (<entity_rls>) AND LOWER(CAST(<col> AS CHAR/TEXT)) LIKE %s ESCAPE '\' LIMIT %s` with parameterized `%keyword%` (`\`-escaped wildcard characters).

---

## 3. MCP Server & OpenAPI REST Tool Contracts

Both **MCP Server** (Streamable HTTP at `/mcp` and Stdio binary `semantic-layer-mcp`) and **OpenAPI REST** (`POST /api/v1/agent/tools/{tool_name}`) wrap the same `AgentToolService` Pydantic service layer. **Zero auth parameters appear in tool schemas.**
* **Service Boundaries vs. Spec 06:** Spec 05 implements the retrieval engine and all 5 Agent tools (REST + MCP + stdio) against narrow storage/infra protocols (`SemanticAssetStore`, `EnumSampleStore`, `RateLimiter`, `WarehouseAdapterResolver`, `AuditSink`). PostgreSQL DDL/migrations, Admin CRUD/crawl/publish endpoints (Sec 4), per-datasource pool manager, and async audit writer live in **Spec 06**.
* **Error Envelope Parity:** Failures raise/serialize `SelfHealingError` with `trace_id`. REST endpoints return the matching HTTP status (`403`/`422`/`429`/`501`/`502`/`504`) and JSON body; MCP tools raise FastMCP `ToolError` containing the JSON-serialized envelope (`isError=true`), keeping SQL redacted when `caller.can_view_compiled_sql` is `false`.

### 3.1 Tool Summary & Progressive Workflow

```text
search_semantic_assets ──▶ get_model_details ──▶ lookup_dimension_values ──▶ execute_semantic_query ──▶ explain_query_lineage (P1)
```

#### Tool 1: `search_semantic_assets` (P0)
* **Input:**
  ```json
  {
    "query": "华东区 有效成交额 客户行业",
    "domain": null,
    "asset_types": ["entity", "metric", "glossary", "verified_query"],
    "top_k": 5
  }
  ```
* **Output:** Compact list of matched `entities` (name, display_name, summary), `metrics` (name, display_name, entity, type, description), `glossary` definitions, and `verified_queries` (question + reference DSL).

#### Tool 2: `get_model_details` (P0)
* **Input:**
  ```json
  {
    "entity_names": ["sales_order", "customer"],
    "metric_names": ["valid_gmv"],
    "domain": null
  }
  ```
* **Output:** Full entity metadata (`primary_key`, `default_time_dimension`, `partition` requirement & `max_range_days`, `caveats`), accessible `dimensions` (type, description, enum preview if small), metric definitions/units, and **role-qualified relationship paths** (e.g., `shipping_address.* -> address`, `billing_address.* -> address`, `to_customer.* -> customer`) so the Agent emits unambiguous DSL on its first attempt.

#### Tool 3: `lookup_dimension_values` (P0)
* **Input:**
  ```json
  {
    "entity": "sales_order",
    "dimension": "region",
    "keyword": "华东区",
    "limit": 10
  }
  ```
* **Output:**
  ```json
  {
    "entity": "sales_order",
    "dimension": "region",
    "matches": [
      {
        "value": "EAST_CHINA",
        "aliases": ["华东", "华东区"],
        "confidence": 1.0,
        "source": "dictionary"
      }
    ]
  }
  ```

#### Tool 4: `execute_semantic_query` (P0)
* **Input:** `SemanticQueryDSL` (see [02-yaml-dsl-schema.md](./02-yaml-dsl-schema.md#2-semantic-query-dsl-specification-execute_semantic_query)).
* **Execution & `dry_run`:** Validates DSL (`DSLValidator`), compiles SQL (`CompilerPipeline` with default `PartitionGuard`, `RLSInjector`, `ASTGuard`), and—unless `dry_run: true`—executes via `QueryExecutor` + `ResultFormatter`. Emits a redacted `AuditEvent` (no credentials, claims, or unauthorized SQL) to an async `AuditSink` protocol. Decimal values serialize as strings to preserve exact precision.
* **Output (`FR-306`):**
  ```json
  {
    "query_id": "qry_01JF...",
    "trace_id": "tr_01JF...",
    "dry_run": false,
    "columns": [
      {"name": "customer.industry", "type": "string", "role": "dimension"},
      {"name": "sales_order.order_date", "type": "date", "role": "time_dimension"},
      {"name": "valid_gmv", "type": "decimal", "role": "metric", "non_additive": false}
    ],
    "rows": [
      {"customer.industry": "Retail", "sales_order.order_date": "2026-01-01", "valid_gmv": "1250000.50"}
    ],
    "row_count": 1,
    "is_truncated": false,
    "truncation_reason": null,
    "execution_time_ms": 142,
    "lineage_summary": {
      "datasource": "prod_doris",
      "applied_filters": [
        "sales_order.dt >= '2026-01-01' AND sales_order.dt < '2026-12-01'",
        "sales_order.region_code = 'EAST_CHINA'",
        "[RLS] sales_order.tenant_id = '<redacted>'"
      ],
      "metric_definitions": {
        "valid_gmv": "SUM(sales_order.total_amount) WHERE is_test = 0 AND order_status IN (2,3,4)"
      },
      "compiled_sql": "SELECT ..."
    }
  }
  ```
  *(Note: `compiled_sql` is omitted or masked when `caller.can_view_compiled_sql` is `false`.)*

#### Tool 5: `explain_query_lineage` (P1 — Interface Reserved in V1.0)
* **Input:** `{"query_id": "qry_01JF..."}`
* **Behavior in V1.0:** Registered on REST, MCP, and stdio proxy; returns HTTP `501` (`FEATURE_NOT_AVAILABLE`, `retryable_by_agent: false`) until full lineage lookup from `query_audit_logs` is enabled in P1.

---

## 4. Admin & Control-Plane REST Endpoints *(Implemented in Spec 06)*

| Endpoint | PRD Ref | Purpose |
| --- | --- | --- |
| `POST /api/v1/admin/datasources` | `FR-101` | Create datasource with AES-256-GCM encrypted credentials |
| `POST /api/v1/admin/datasources/{id}/test` | `FR-101` | Connectivity + read-only privilege probe (≤5s timeout) |
| `POST /api/v1/admin/datasources/{id}/crawl` | `FR-102` | Batched metadata crawl (`schemas[]`) into `schema_snapshots` |
| `POST /api/v1/admin/models/{domain}/validate` | `FR-203` | Dry-run static validation of YAML bundle (returns line-numbered errors) |
| `POST /api/v1/admin/models/{domain}/publish` | `FR-201` | Validate, snapshot version, build IR, sync `pgvector` + `tsvector` |
| `GET /api/v1/admin/models/{domain}/export` | `FR-201` | Export canonical YAML bundle for Git PRs |
| `GET /api/v1/admin/audit/queries` | `FR-601` | Paginated query audit search (filter by user, time, status, `query_id`) |

---

## 5. Self-Healing Error Response Catalog

All validation, planning, and guardrail failures return a consistent JSON structure allowing Agents to self-correct within 1–2 retries:

```json
{
  "error_code": "AMBIGUOUS_JOIN_PATH",
  "http_status": 422,
  "retryable_by_agent": true,
  "message": "...",
  "details": {},
  "suggested_fix": "..."
}
```

| `error_code` | HTTP | Retryable | Trigger & `suggested_fix` |
| --- | --- | --- | --- |
| `UNKNOWN_METRIC` / `UNKNOWN_DIMENSION` | 422 | Yes | Returns top 3 closest names from `get_model_details` |
| `AMBIGUOUS_ENUM_ALIAS` | 422 | Yes | Alias matches multiple codes; lists candidate `{code, aliases}` |
| `AMBIGUOUS_JOIN_PATH` | 422 | Yes | Tied Yen paths; lists `candidate_paths` with descriptions & `join_hints` syntax |
| `UNREACHABLE_DIMENSION` | 422 | Yes | No grain-safe path from metric entity to dimension |
| `INCOMPATIBLE_DIMENSION_GRAIN` | 422 | Yes | Dimension missing from one fact in multi-grain query; suggest dropping or opting into `null_pad`/`broadcast` |
| `UNSCOPED_UNSHARED_FILTER` | 422 | Yes | Filter on unshared dimension lacks `scope_entity` |
| `MISSING_PARTITION_FILTER` | 422 | Yes | Large table lacks bounded partition predicate; returns `partition_dimension` & `max_range_days` |
| `PARTITION_RANGE_EXCEEDED` | 422 | Yes | Requested `date_range` exceeds `max_range_days`; returns exact limit |
| `RLS_CONTEXT_MISSING` | 403 | No | Required auth claim missing/empty (fail-closed) |
| `TENANT_FORBIDDEN` | 403 | No | Authenticated tenant is excluded from `domain.allowed_tenants` |
| `RATE_LIMITED` | 429 | Yes | Tier 2 live-lookup quota exhausted; include `Retry-After` guidance |
| `FEATURE_NOT_AVAILABLE` | 501 | No | Reserved P1 interface (`explain_query_lineage`) in V1.0 |
| `AST_SECURITY_VIOLATION` | 400/403 | No | Read-only AST check rejected unexpected node/function |
| `QUERY_TIMEOUT` | 504 | Yes | Exceeded 30s execution limit; suggest narrowing `date_range` or adding filters |
| `WAREHOUSE_EXECUTION_ERROR` | 502 | Conditional | Sanitized DB driver error (with `trace_id`, never raw credentials) |
