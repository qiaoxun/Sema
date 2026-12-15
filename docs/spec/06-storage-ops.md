# 06 — Metadata Storage, Connection Pooling & Operations

## 1. PostgreSQL Metadata Schema (`pgvector` + `pg_trgm`)

All internal state lives in a single PostgreSQL 16+ database with extensions `vector` (`pgvector`) and `pg_trgm`.

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. DataSources (FR-101)
CREATE TABLE datasources (
    id                  UUID PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    dialect             TEXT NOT NULL CHECK (dialect IN ('postgresql', 'mysql', 'doris')),
    host                TEXT NOT NULL,
    port                INTEGER NOT NULL,
    database_name       TEXT NOT NULL,
    username            TEXT NOT NULL,
    encrypted_secret    BYTEA NOT NULL,         -- AES-256-GCM ciphertext + nonce + tag
    secret_kid          TEXT NOT NULL,          -- Master key version ID
    ssl_mode            TEXT NOT NULL DEFAULT 'require',
    pool_config         JSONB NOT NULL DEFAULT '{}'::jsonb,
    max_limit_rows      INTEGER NOT NULL DEFAULT 500,
    query_timeout_sec   INTEGER NOT NULL DEFAULT 30,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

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
    metadata_json       JSONB NOT NULL,         -- Compact card payload & enum mappings
    search_text         TEXT NOT NULL,          -- Raw display/description text
    tsv                 TSVECTOR NOT NULL,      -- to_tsvector('simple', jieba_tokenized_text)
    embedding           VECTOR(1024) NOT NULL,  -- Configurable model dimension
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_assets_version ON semantic_assets (version_id, asset_type);
CREATE INDEX idx_assets_tsv ON semantic_assets USING GIN (tsv);
CREATE INDEX idx_assets_trgm ON semantic_assets USING GIN (search_text gin_trgm_ops);
CREATE INDEX idx_assets_vec ON semantic_assets USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- 5. Full-Chain Query Audit Logs (FR-601, monthly partitioned, 30-day retention)
CREATE TABLE query_audit_logs (
    query_id            TEXT NOT NULL,
    trace_id            TEXT NOT NULL,
    tenant_id           TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    tool_name           TEXT NOT NULL,
    domain_name         TEXT,
    datasource_id       UUID,
    request_dsl         JSONB,
    compiled_sql        TEXT,
    status              TEXT NOT NULL CHECK (status IN ('success', 'blocked', 'validation_error', 'timeout', 'db_error')),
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

## 2. Batched Schema Crawler (`FR-102`)

To satisfy **100 tables synced within ≤30 seconds**, the crawler avoids per-table `DESCRIBE` loops and issues schema-level metadata queries:

| Dialect | Table & Column Source | Primary Key & Partition Detection |
| --- | --- | --- |
| **PostgreSQL** | `pg_catalog.pg_class` + `pg_attribute` + `pg_description` | `pg_index (indisprimary)` + `pg_partitioned_table` / `pg_partkey` |
| **MySQL 8.0+** | `information_schema.tables` + `information_schema.columns` | `information_schema.key_column_usage` (`PRIMARY`) + `information_schema.partitions` |
| **Apache Doris** | `information_schema.tables` + `information_schema.columns` | `COLUMN_KEY = 'PRI'` / key columns + `SHOW PARTITIONS FROM db.tbl` (batched concurrently with bounded semaphore `max_concurrency=8`) |

Crawled snapshots upsert into `schema_snapshots` inside a single metadata DB transaction.

---

## 3. Isolated DataSource Connection Pool Manager

To guarantee one slow warehouse never exhausts global threads or connections (`PRD Sec 6`):

1. **Per-DataSource Pool Isolation:** Each `datasource_id` owns an independent async pool (`psycopg_pool.AsyncConnectionPool` for PostgreSQL; `asyncmy.Pool` for MySQL/Doris) keyed by `(datasource_id, config_hash)`.
2. **Pool Bounds & Circuit Protection:**
   * Default `min_size=1`, `max_size=16`, `acquire_timeout=3s`.
   * Separate **control connection slot** reserved outside the query pool for issuing `pg_cancel_backend` / `KILL QUERY` even when the main pool is saturated.
   * Per-datasource health state: if credential rotation or edit occurs, drain old pool gracefully after active queries finish and swap to the new `config_hash` pool.
3. **Internal Metadata DB Isolation:** Metadata DB uses its own dedicated `AsyncConnectionPool`, completely decoupled from customer warehouse pools.

---

## 4. Observability & Audit Lifecycle (`FR-601`, Sec 6)

### 4.1 Async Audit Writer

* Tool handlers push `AuditEvent` objects into a bounded `asyncio.Queue` (e.g., capacity `10,000`).
* A background batch flusher writes up to `100` rows or every `250 ms` to `query_audit_logs`.
* On graceful shutdown (`SIGTERM`), the flusher drains the queue before exiting.
* A scheduled daily retention job drops audit partitions older than 30 days (`DROP TABLE query_audit_logs_YYYY_MM` after retention cutoff).

### 4.2 Prometheus Metrics & OpenTelemetry

| Metric Name | Labels | Purpose |
| --- | --- | --- |
| `sl_tool_calls_total` | `tool`, `transport`, `status`, `error_code` | Tracks request volume & error breakdown |
| `sl_compile_duration_seconds` | `domain`, `dialect` | Monitors P95 ≤ 200 ms compiler SLA |
| `sl_retrieval_duration_seconds` | `domain` | Monitors P95 ≤ 500 ms search SLA |
| `sl_warehouse_exec_duration_seconds` | `datasource`, `dialect` | Isolates warehouse vs layer latency |
| `sl_guardrail_blocks_total` | `rule` (`rls`, `ast`, `partition`, `timeout`) | Security & resource protection telemetry |
| `sl_pool_in_use_connections` | `datasource` | Detects connection saturation early |

OpenTelemetry spans cover `auth` → `retrieval` → `compile` → `warehouse_exec`, propagating `trace_id` into HTTP headers, MCP responses, and `query_audit_logs`.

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
