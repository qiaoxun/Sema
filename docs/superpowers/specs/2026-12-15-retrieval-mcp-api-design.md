# Retrieval, Enum Resolution, and Agent API Design

## Status

Approved after the Spec 05 design interview on 2026-12-15. This design covers the full scope of `docs/spec/05-retrieval-mcp-api.md` and aligns it with the existing security guardrails, seven-stage compiler pipeline, FastMCP transport, and async PostgreSQL metadata store.

## Goal

Provide secure, tenant-scoped semantic discovery, enum resolution, query execution, model administration, and audit operations through one Pydantic service layer shared by REST, Streamable HTTP MCP, and local stdio MCP.

## Decisions

- Implement the complete Spec 05 scope. `explain_query_lineage` is registered in V1.0 but remains an explicit HTTP 501/interface-reserved operation.
- Use versioned Alembic migrations for PostgreSQL 16+ with mandatory `vector` and `pg_trgm` extensions. Migration or readiness fails when required extensions are unavailable; there is no lexical-only schema fallback.
- Support PostgreSQL, MySQL, and Apache Doris warehouse datasources. ClickHouse remains out of scope.
- Store datasource credentials with the existing AES-256-GCM `CredentialCipher`. Connection settings are structured and typed; arbitrary DSNs are rejected. Credential updates create a new encrypted version and activate it only after a successful read-only probe.
- Scope control-plane and retrieval resources by tenant. Exact configured roles and server-derived capabilities authorize operations. Ordinary administrators and publishers are tenant-scoped; `platform_admin` is the explicit cross-tenant capability.
- Publish immutable model versions. A publish preflight validates the bundle synchronously. Successful preflight creates a PostgreSQL-backed asynchronous operation. Asset construction, embedding generation, and index writes happen in the worker. A version becomes active only after the complete index is ready.
- Serialize publishes per tenant/domain with a PostgreSQL advisory lock and optional `If-Match` active-version checking. Incomplete or cancelled work never changes the active pointer.
- Persist asynchronous operations in PostgreSQL. In-process workers claim jobs with leases using `FOR UPDATE SKIP LOCKED`, renew leases, reclaim expired work, retry only classified transient failures, and support bounded cancellation.
- Use one shared service layer for REST and MCP. Local stdio calls the service directly; proxy stdio calls the authenticated REST tool routes. Tool schemas contain no authentication parameters.
- Use PostgreSQL-backed token buckets. Apply the required live-lookup limit per `(tenant_id, datasource_id, user_id)` and bounded limits to all agent and administrative tools.
- Build semantic asset cards for entities, metrics, glossary entries, and verified queries. Exclude credentials, tenant identifiers, raw row values, sensitive enum contents, and configured sensitive metadata from tokenized text and embeddings.
- Tokenize Chinese with `jieba.cut_for_search()`, normalize underscores/dots/camelCase, and let PostgreSQL `simple` process remaining multilingual text. Preserve original display fields separately.
- Use configurable OpenAI-compatible embeddings with private/on-prem endpoints by default. Cloud endpoints require explicit configuration. The index records model identity and dimension; incompatible model or dimension changes create a new index namespace and atomically switch after backfill.
- Use RRF with default weights `w_vec=0.6` and `w_bm25=0.4`, candidate pools of `4 * top_k`, optional bounded trigram exact/code fallback, active-version filtering, stable tie-breaking, and a total result budget. Query-time embedding failures use a bounded lexical fallback and mark the response accordingly.
- Search without a domain scans all active domains visible to the tenant. Every result includes its domain and published version. `top_k` defaults to 5 and caps at 50.
- `get_model_details` with empty selections returns a bounded tenant-visible overview. Specific requests return bounded role-qualified relationship paths, direct and shortest safe multi-hop paths, partition requirements, caveats, dimensions, metrics, and permitted enum previews.
- Tier 1 enum lookup searches YAML mappings and explicit sample-cache entries. Tier 2 live lookup requires both `allow_live_lookup: true` and the server-derived `can_live_lookup_dimensions` capability. Live queries are read-only, RLS-injected, parameterized, escaped, rate-limited, and capped at three seconds.
- Enum matching uses deterministic exact, alias, prefix, token, and similarity tiers. A top-score tie or score difference of at most `0.02` returns `AMBIGUOUS_ENUM_ALIAS` rather than guessing.
- `execute_semantic_query` uses the existing `CompilerPipeline` and `QueryExecutor`. Server-derived tenant/RLS predicates cannot be replaced or broadened by DSL tenant filters. Results use the existing hard 64 KiB budget and serialize decimals as strings.
- All REST and MCP failures use one `AgentError` envelope with `error_code`, `http_status`, `retryable_by_agent`, `message`, `details`, `suggested_fix`, and `trace_id`. Driver messages are sanitized.
- Query audit records contain redacted normalized DSL and metadata. They never store credentials, claims, secret-like literals, or unauthorized SQL. Audit writes are bounded and best-effort with metrics and structured logs on loss. Default retention is 90 days and is configurable within an enforced maximum.
- Audit search uses stable cursor pagination ordered by `(created_at DESC, id DESC)`, page size capped at 100, and tenant/user/time/status/query filters.
- Canonical model export is deterministic YAML with stable ordering, published-version metadata, no credentials, and an `ETag` derived from the version checksum.

## Architecture

### Service boundaries

`retrieval/models.py` contains request and response DTOs. `retrieval/search.py` owns hybrid search orchestration and RRF. `retrieval/tokenizer.py` owns deterministic normalization. `retrieval/embeddings.py` owns the OpenAI-compatible client, provider policy, bounded retries, and query embedding cache. `retrieval/assets.py` constructs cards from `DomainIR` and published YAML.

`retrieval/model_details.py` reads immutable IR snapshots and produces bounded agent-facing metadata. `retrieval/enum_lookup.py` owns dictionary matching, sample-cache lookup, ambiguity scoring, and live lookup through a narrow warehouse adapter. `retrieval/rate_limiter.py` provides the PostgreSQL token bucket.

`operations/` contains the persisted operation model, repository, worker, lease handling, cancellation, and retry classification. `admin/` contains typed datasource, crawl, model lifecycle, export, and audit services. These services depend on repository protocols rather than route or MCP objects.

`api/agent_router.py` and `api/admin_router.py` become thin adapters. `api/mcp_server.py` invokes the same service methods as REST. `mcp_stdio.py` keeps its existing proxy/local transport split and does not duplicate business logic.

### Storage

Alembic creates tenant-scoped datasource and domain records, versioned credentials, immutable schema snapshots, model versions, semantic assets, enum sample cache, persisted operations, and query audit records. Required extensions are installed or the migration fails. The semantic asset vector dimension is a deployment-level index setting; a dimension change uses a new index namespace rather than an in-place incompatible alteration.

The metadata DB remains isolated from warehouse pools. Warehouse datasource pools remain isolated per datasource and use the existing execution adapter contract. Schema crawls use dialect-specific catalog queries, bounded concurrency, and one atomic snapshot activation.

### Publish and indexing flow

1. Authenticate and authorize the request.
2. Validate the YAML bundle and dependencies synchronously, including line-numbered issues, tenant/domain ownership, and optional active-version precondition.
3. Persist an idempotent operation and immutable draft/version metadata.
4. Worker claims the operation, obtains the tenant/domain advisory lock, and builds canonical asset cards.
5. Worker tokenizes cards, batches embedding requests, validates dimensions, and writes a complete versioned search index.
6. Worker atomically updates the domain's active version pointer and marks the operation successful.
7. Audit the state transition without secrets or unauthorized SQL.

The old active version remains queryable until step 6. Restarted workers reclaim expired leases. Cancellation deletes or marks incomplete artifacts and never activates them.

### Retrieval flow

1. Authenticate and resolve the tenant-visible active-version set.
2. Validate bounded request parameters.
3. Compute a cached query embedding and tokenized query concurrently.
4. Execute one metadata SQL query over vector, `tsvector`, and bounded trigram candidate sets.
5. Fuse candidates with RRF, apply active-version and tenant filters, deduplicate, stable-sort, and enforce the total result budget.
6. If embedding generation fails within the deadline, run lexical/trigram fallback and mark `search_mode`.
7. Serialize only permitted compact cards. Never expose internal SQL or sensitive metadata.

### Query and enum flow

The model-details service reads the immutable active IR and resolves only tenant-visible domains. It applies sensitivity and response-size policies before returning data. Enum lookup first checks model mappings and cached samples. Live lookup is only entered when the YAML and capability checks pass, and it compiles a bounded parameterized distinct-value query through the existing RLS and read-only execution seams.

Query execution compiles the caller DSL with the existing secure pipeline, formats rows with the existing byte/row limits, constructs a response envelope with trace/query IDs and lineage summary, and submits a redacted audit event. SQL remains available internally for execution and privileged audit, but response middleware continues to redact it for callers without `can_view_compiled_sql`.

## API contracts

The REST tool routes are:

- `POST /api/v1/agent/tools/search_semantic_assets`
- `POST /api/v1/agent/tools/get_model_details`
- `POST /api/v1/agent/tools/lookup_dimension_values`
- `POST /api/v1/agent/tools/execute_semantic_query`
- `POST /api/v1/agent/tools/explain_query_lineage`

The MCP tools expose the same Pydantic input/output models. `explain_query_lineage` returns `FEATURE_NOT_AVAILABLE` with HTTP 501 semantics.

The admin routes cover datasource create/update/test, schema crawl, model validate/publish/export, operation status/cancel, enum sample seed, and cursor-paginated audit search. Long-running crawl and publish requests return `202 Accepted` with an operation reference. Every mutation accepts `Idempotency-Key`; same-key/different-input conflicts are rejected.

Every endpoint returns a trace ID. Expected failures map to the catalog in Spec 05. Authentication failures remain 401, authorization failures remain 403, validation and agent-correctable compiler failures remain 422, rate limits are 429 with `Retry-After`, warehouse failures are sanitized 502, and timeout is 504.

## Error and security behavior

- Missing or invalid credentials return 401 before service work.
- Missing tenant/RLS context, unauthorized roles, cross-tenant access, and forbidden capabilities return 403.
- Unknown assets, ambiguous aliases, invalid selections, and bounded-input violations return structured 422 errors.
- SQL, DSNs, credential material, claim values, raw enum values marked sensitive, and provider response bodies never enter outward errors or ordinary audit logs.
- Caller DSL tenant filters are rejected when they contradict or broaden server-derived scope. Matching redundant predicates never replace injected RLS.
- Live lookup and warehouse execution use read-only privilege checks, parameter binding, backend timeouts, and active cancellation.
- Request and response payloads remain within the global 64 KiB hard ceiling; lower deployment limits are allowed.

## Testing and verification

Unit tests cover tokenization, embedding response validation, cache behavior, RRF ranking, deterministic tie-breaking, asset card construction, model-detail sensitivity, enum scoring/ambiguity, SQL escaping, token buckets, operation transitions, retry classification, error mapping, redaction, and export determinism.

Integration tests cover Alembic migrations against PostgreSQL with required extensions, repository tenant scoping, semantic search queries, model publish activation, lease recovery, rate limiting across workers, schema snapshots, audit retention/pagination, and configured PostgreSQL/MySQL/Doris warehouse adapters. Tests skip only when optional service URLs or extensions are absent; malformed configured services fail.

API tests cover REST and MCP parity, authentication/authorization, idempotency, 202 operation responses, 501 lineage behavior, SQL redaction, error envelopes, and stdio proxy/local parity. Existing compiler and security tests remain green.

Verification commands are `pytest`, `pytest --cov=src --cov-report=term-missing`, `ruff check src tests`, `python -m compileall src`, Alembic upgrade/downgrade checks, and Docker build. The changed code must maintain at least 80% coverage, with no critical or high security findings.

## Scope boundaries

This release does not add live JWKS discovery, ClickHouse execution, an external queue or Redis dependency, automatic warehouse sampling during ordinary crawls, asynchronous query execution, or full lineage explanation. Those boundaries are represented by explicit interfaces and structured errors where needed.
