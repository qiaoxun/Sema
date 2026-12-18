# 06 — Metadata Storage, Connection Pooling & Operations

## 1. PostgreSQL Metadata Schema (`pgvector` + `pg_trgm`)

All internal state lives in a single PostgreSQL 16+ database with extensions `vector` (`pgvector`) and `pg_trgm`.

### 1.1 Migration & Bootstrap Strategy
* Schema changes are managed via **ordered raw SQL migrations** (`src/semantic_layer/storage/migrations/NNN_*.sql`) tracked in a `schema_migrations (version TEXT PRIMARY KEY, checksum_sha256 TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())` table.
* Migrations execute via `semanticctl db migrate` (and optionally on startup when `Settings.auto_migrate=True`).

### 1.2 Core Schema DDL

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. DataSources (FR-101)
CREATE TABLE datasources (
    id                  UUID PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    tenant_id           TEXT,                   -- NULL = platform-global; non-null = tenant-scoped admin access
    dialect             TEXT NOT NULL CHECK (dialect IN ('postgresql', 'mysql', 'doris')),
    host                TEXT NOT NULL,
    port                INTEGER NOT NULL,
    database_name       TEXT NOT NULL,
    username            TEXT NOT NULL,
    encrypted_secret    BYTEA NOT NULL,         -- AES-256-GCM ciphertext + nonce + tag (AAD = datasource_id)
    secret_kid          TEXT NOT NULL,          -- Master key version ID
    ssl_mode            TEXT NOT NULL DEFAULT 'require',
    pool_config         JSONB NOT NULL DEFAULT '{}'::jsonb,
    max_limit_rows      INTEGER NOT NULL DEFAULT 500,
    query_timeout_sec   INTEGER NOT NULL DEFAULT 30,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_datasources_tenant ON datasources (tenant_id);

-- 2. Crawled Physical Schema Snapshots (FR-102, V1.1 FR-104 diff hook)
CREATE TABLE schema_snapshots (
    id                  UUID PRIMARY KEY,
    datasource_id       UUID NOT NULL REFERENCES datasources(id) ON DELETE CASCADE,
    schema_name         TEXT NOT NULL,
    table_name          TEXT NOT NULL,
    table_comment       TEXT,
    columns_json        JSONB NOT NULL,         -- [{name, type, nullable, comment, is_pk}]
    partition_info      JSONB,                  -- Detected partition columns & type
    crawled_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (datasource_id, schema_name, table_name)
);

-- 3. Business Domains & Versioned YAML Bundles (FR-201, V1.1 FR-204 ready)
CREATE TABLE domains (
    id                      UUID PRIMARY KEY,
    name                    TEXT NOT NULL UNIQUE,
    tenant_id               TEXT,               -- NULL = platform-global; non-null = tenant-scoped admin access
    display_name            TEXT,
    datasource_id           UUID NOT NULL REFERENCES datasources(id),
    published_version_id    UUID,               -- Points to active model_versions.id
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE model_versions (
    id                  UUID PRIMARY KEY,
    domain_id           UUID NOT NULL REFERENCES domains(id) ON DELETE CASCADE,
    version_num         INTEGER NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('draft', 'published', 'archived')),
    yaml_bundle         JSONB NOT NULL,         -- {file_path: raw_yaml_text} lossless SSOT
    compiled_ir         JSONB NOT NULL,         -- Serialized entities, metrics, multigraph
    checksum_sha256     TEXT NOT NULL,
    created_by          TEXT NOT NULL,
    published_at        TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (domain_id, version_num)
);

-- 4. Hybrid Search Index (search_semantic_assets & Tier-1 Enum Lookup)
CREATE TABLE semantic_assets (
    id                  UUID PRIMARY KEY,
    domain_id           UUID NOT NULL REFERENCES domains(id) ON DELETE CASCADE,
    version_id          UUID NOT NULL REFERENCES model_versions(id) ON DELETE CASCADE,
    asset_type          TEXT NOT NULL CHECK (asset_type IN ('entity', 'metric', 'glossary', 'verified_query')),
    asset_name          TEXT NOT NULL,
    metadata_json       JSONB NOT NULL,         -- Compact card payload & Tier-1 enum_values cache
    search_text         TEXT NOT NULL,          -- Raw display/description text
    tsv                 TSVECTOR NOT NULL,      -- to_tsvector('simple', jieba_tokenized_text)
    embedding           VECTOR(1024),           -- Configurable model dimension; NULL on embedding fallback
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_assets_version ON semantic_assets (version_id, asset_type);
CREATE INDEX idx_assets_tsv ON semantic_assets USING GIN (tsv);
CREATE INDEX idx_assets_trgm ON semantic_assets USING GIN (search_text gin_trgm_ops);
CREATE INDEX idx_assets_vec ON semantic_assets USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64)
    WHERE embedding IS NOT NULL;

-- 5. Full-Chain Query Audit Logs (FR-601, monthly partitioned, configurable retention)
CREATE TABLE query_audit_logs (
    query_id            TEXT NOT NULL,
    trace_id            TEXT NOT NULL,
    tenant_id           TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    tool_name           TEXT NOT NULL,
    domain_name         TEXT,
    datasource_name     TEXT,
    datasource_id       UUID,
    request_dsl         JSONB,
    compiled_sql        TEXT,
    status              TEXT NOT NULL CHECK (status IN ('success', 'blocked', 'validation_error', 'rate_limited', 'timeout', 'db_error')),
    error_code          TEXT,
    db_error_code       TEXT,
    compile_ms          INTEGER,
    exec_ms             INTEGER,
    row_count           INTEGER,
    is_truncated        BOOLEAN,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (query_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE INDEX idx_audit_tenant_time ON query_audit_logs (tenant_id, user_id, created_at DESC);
CREATE INDEX idx_audit_status_time ON query_audit_logs (status, created_at DESC);
```

---

## 1B. Admin Control Plane, RBAC & Publish Pipeline

1. **Admin RBAC & Tenant Scoping (`05-retrieval-mcp-api.md` Sec 4):**
   * All `/api/v1/admin/*` routes enforce `require_admin_caller` against `Settings.admin_roles` (`("admin", "semantic_admin")`) and `Settings.platform_admin_roles` (`("platform_admin",)`).
   * Platform admins manage all tenants; tenant-scoped admins may only read/mutate `datasources`, `domains`, and `query_audit_logs` matching `caller.tenant_id` (or domains whose `allowed_tenants` includes `caller.tenant_id`), and `compiled_sql` in audit API responses is redacted when `not caller.can_view_compiled_sql`.
2. **Synchronous Transactional Publish (`PUT /api/v1/admin/models/{domain}/publish`):**
   * Validates YAML via `StaticModelValidator` (`422` on validation errors), compiles `DomainIR`, extracts `semantic_assets` (including Tier-1 `enum_values` inside `metadata_json`), and computes embeddings via `EmbeddingClient` **before** opening the write transaction.
   * If `EmbeddingClient` fails or is unconfigured, publish still succeeds with `embedding = NULL` and returns a non-fatal warning in the response (lexical BM25 + trigram search remains operational).
   * Acquires `pg_advisory_xact_lock(hashtext(domain))`, marks prior published version `archived`, inserts `model_versions` + `semantic_assets`, updates `domains.published_version_id`, commits, and emits `NOTIFY` to refresh `DomainIRCache`.

---

## 2. Batched Schema Crawler (`FR-102`)

To satisfy **100 tables synced within ≤30 seconds**, the crawler avoids per-table `DESCRIBE` loops and issues schema-level metadata queries:

| Dialect | Table & Column Source | Primary Key & Partition Detection |
| --- | --- | --- |
| **PostgreSQL** | `pg_catalog.pg_class` + `pg_attribute` + `pg_description` | `pg_index (indisprimary)` + `pg_partitioned_table` / `pg_partkey` |
| **MySQL 8.0+** | `information_schema.tables` + `information_schema.columns` | `information_schema.key_column_usage` (`PRIMARY`) + `information_schema.partitions` |
| **Apache Doris** | `information_schema.tables` + `information_schema.columns` | `COLUMN_KEY = 'PRI'` / key columns + `SHOW PARTITIONS FROM db.tbl` (batched concurrently with bounded semaphore `max_concurrency=8`) |

Crawled snapshots upsert into `schema_snapshots` synchronously inside a single bounded metadata DB transaction via `POST /api/v1/admin/datasources/{id}/crawl`.
Tier-1 `enum_values` used by Spec 05's `EnumSampleStore` (`lookup_dimension_values`) live inside `semantic_assets.metadata_json` (populated on model publish from YAML definitions, with optional bounded warehouse pre-sampling).

---

## 3. Isolated DataSource Connection Pool Manager

To guarantee one slow warehouse never exhausts global threads or connections (`PRD Sec 6`):

1. **Per-DataSource Pool Isolation:** `DatasourcePoolManager` (implementing `WarehouseAdapterResolver`) owns an independent lazy async pool per `datasource_id` (`psycopg_pool.AsyncConnectionPool` for PostgreSQL; `asyncmy.Pool` for MySQL/Doris) keyed by `(datasource_id, dsn_version / config_hash)`.
2. **Pool Bounds & Circuit Protection:**
   * Default `min_size=1`, `max_size=20`, `acquire_timeout=3s`.
   * Separate **control connection slot** reserved outside the query pool for issuing `pg_cancel_backend` / `KILL QUERY` even when the main pool is saturated.
   * Per-datasource lifecycle & key rotation: if DSN/config changes or a datasource is deleted, swap in the new pool (if updated) and drain the old pool gracefully in the background once active queries finish (with drain timeout). Key rotation uses `CredentialCipher` active `kid` plus `semanticctl rotate-keys`.
3. **Internal Metadata DB Isolation:** Metadata DB uses its own dedicated `AsyncConnectionPool`, completely decoupled from customer warehouse pools.

---

## 4. Observability & Audit Lifecycle (`FR-601`, Sec 6)

### 4.1 Async Audit Writer & Partition Retention

* `AuditEvent` carries optional `compiled_sql` (masked in `GET /api/v1/admin/audit/queries` when `not caller.can_view_compiled_sql`).
* Tool handlers push `AuditEvent` objects into a bounded `asyncio.Queue` (capacity `10,000`); overflow drops cleanly without blocking queries and increments `sl_audit_dropped_total`.
* A background batch flusher writes up to `500` rows or every `2s` to `query_audit_logs`.
* On graceful shutdown (`SIGTERM`), the flusher drains remaining queued events (bounded flush timeout) before closing `MetadataDB`.
* Monthly partition auto-creation (`ensure_monthly_partitions`) + retention cleanup (`semanticctl db maintain`, dropping partitions older than configurable `Settings.audit_retention_days`, default `30` days).

### 4.2 Prometheus Metrics & OpenTelemetry

| Metric Name | Labels | Purpose |
| --- | --- | --- |
| `sl_tool_calls_total` | `tool`, `transport`, `status`, `error_code` | Tracks request volume & error breakdown |
| `sl_compile_duration_seconds` | `domain`, `dialect` | Monitors P95 ≤ 200 ms compiler SLA |
| `sl_retrieval_duration_seconds` | `domain` | Monitors P95 ≤ 500 ms search SLA |
| `sl_warehouse_exec_duration_seconds` | `datasource`, `dialect` | Isolates warehouse vs layer latency |
| `sl_guardrail_blocks_total` | `rule` (`rls`, `ast`, `partition`, `timeout`) | Security & resource protection telemetry |
| `sl_pool_in_use_connections` | `datasource` | Detects connection saturation early |
| `sl_audit_dropped_total` | `reason` | Tracks non-blocking audit queue overflow drops |

OpenTelemetry wires an in-process `TracerProvider` covering `auth` → `retrieval` → `compile` → `warehouse_exec`, syncing `X-Trace-Id` / `CallerContext.trace_id` into HTTP headers, MCP responses, and `query_audit_logs`, with optional OTLP HTTP/JSON export when `otel_exporter_otlp_endpoint` is configured (no-op exporter otherwise).

### 4.3 Local User Accounts & Security Audit

* Ordered migrations `002_users.sql`, `004_user_management.sql`, `005_admin_audit.sql`, and `006_login_rate_limits.sql` add password accounts, account versions, partitioned account-administration events, and shared login throttling. The username migration takes an exclusive lock while it checks and canonicalizes existing rows; conflicting or invalid usernames stop the migration for operator repair.
* Local JWTs include a stable account UUID and `auth_version`. The API checks active status, tenant, UUID, and version against PostgreSQL on every local-token request. A password reset, role/scope change, tenant move, disable, password change, or session revocation invalidates previous local tokens. External JWT/HMAC callers remain on their existing path. **Legacy local JWTs issued before the `auth_type=local` claim cannot be distinguished from external JWTs**; at rollout, let the previous maximum token lifetime expire or coordinate signing-key rotation (which may also invalidate external HS256 tokens).
* Password login uses a PostgreSQL-backed token bucket shared across API workers. Bucket keys are HMACed with the metadata master key. Forwarded IP headers are ignored unless the direct peer is in `SL_TRUSTED_PROXY_IPS`; configure this only for trusted proxy CIDRs, and configure those proxies to replace or append forwarding headers safely.
* The current `admin_audit_events` partition is ensured before each audited write as a fallback, and startup / `semanticctl db migrate` provision current and future partitions. Schedule `semanticctl db maintain --admin-retention-days 365` at least monthly (especially when automatic migration/maintenance is disabled); this drops expired monthly partitions rather than deleting individual rows. API audit queries are also bounded to the configured retention window.
* `SL_DEVELOPMENT_MODE=true` is required to accept the built-in Docker Compose bootstrap credential. Production deployments must set it to `false` and supply a unique bootstrap password through `SL_BOOTSTRAP_ADMIN_PASSWORD`. New bootstrap accounts require a password change at first sign-in.

---

## 5. Private Deployment & V1.1 / V2.0 Evolution Hooks

### 5.1 Docker & Helm Topology

```text
Ingress / API Gateway (TLS + JWT/HMAC)
  ├── SemanticLayer API & MCP Pods (Stateless, HPA on CPU/latency, ≥2 replicas)
  ├── PostgreSQL 16 + pgvector (StatefulSet / Managed PG)
  └── Optional: Local Embedding Service (TEI / vLLM running BGE-M3 for air-gapped VPCs)
```

### 5.2 Forward Compatibility With V1.1 & V2.0

| Future Feature | V1.0 Design Hook Already Present |
| --- | --- |
| **`FR-103` Enum Sampling** | `semantic_assets.metadata_json` + Tier-1 sample cache path in `lookup_dimension_values` |
| **`FR-104` Schema Drift Alerts** | `schema_snapshots` vs `model_versions.compiled_ir` column diffing |
| **`FR-204` Draft & Rollback** | `model_versions.status` (`draft`/`published`/`archived`) + `domains.published_version_id` pointer |
| **`FR-403` CLS & PII Masking** | Dimension `sensitivity: pii_mask` field in YAML + `CallerContext.roles` filtering in `get_model_details` & outer AST projection |
| **`explain_query_lineage`** | `query_audit_logs` already captures `query_id`, `compiled_sql`, `request_dsl` |
| **V2.0 Caching & New Dialects** | `model_versions.checksum_sha256` + `CallerContext` RLS key form deterministic cache keys; `sqlglot` natively supports Snowflake, ClickHouse, StarRocks, and Hive |
