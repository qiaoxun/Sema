CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 0. Ordered SQL Migration Ledger
CREATE TABLE IF NOT EXISTS schema_migrations (
    version             TEXT PRIMARY KEY,
    checksum_sha256     TEXT NOT NULL,
    applied_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 1. DataSources (FR-101)
CREATE TABLE IF NOT EXISTS datasources (
    id                  UUID PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    tenant_id           TEXT,                   -- NULL = platform-global, non-null = tenant-scoped admin access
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

CREATE INDEX IF NOT EXISTS idx_datasources_tenant ON datasources (tenant_id);

-- 2. Crawled Physical Schema Snapshots (FR-102, V1.1 FR-104 diff hook)
CREATE TABLE IF NOT EXISTS schema_snapshots (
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
CREATE TABLE IF NOT EXISTS domains (
    id                      UUID PRIMARY KEY,
    name                    TEXT NOT NULL UNIQUE,
    tenant_id               TEXT,               -- NULL = platform-global, non-null = tenant-scoped admin access
    display_name            TEXT,
    datasource_id           UUID NOT NULL REFERENCES datasources(id),
    published_version_id    UUID,               -- Points to active model_versions.id
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS model_versions (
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
CREATE TABLE IF NOT EXISTS semantic_assets (
    id                  UUID PRIMARY KEY,
    domain_id           UUID NOT NULL REFERENCES domains(id) ON DELETE CASCADE,
    version_id          UUID NOT NULL REFERENCES model_versions(id) ON DELETE CASCADE,
    asset_type          TEXT NOT NULL CHECK (asset_type IN ('entity', 'metric', 'glossary', 'verified_query')),
    asset_name          TEXT NOT NULL,
    metadata_json       JSONB NOT NULL,         -- Compact card payload & Tier-1 enum_values cache
    search_text         TEXT NOT NULL,          -- Raw display/description text
    tsv                 TSVECTOR NOT NULL,      -- to_tsvector('simple', jieba_tokenized_text)
    embedding           VECTOR(1024),           -- Configurable model dimension, NULL on embedding fallback
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_assets_version ON semantic_assets (version_id, asset_type);
CREATE INDEX IF NOT EXISTS idx_assets_tsv ON semantic_assets USING GIN (tsv);
CREATE INDEX IF NOT EXISTS idx_assets_trgm ON semantic_assets USING GIN (search_text gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_assets_vec ON semantic_assets USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64)
    WHERE embedding IS NOT NULL;

-- 5. Full-Chain Query Audit Logs (FR-601, monthly partitioned, configurable retention)
CREATE TABLE IF NOT EXISTS query_audit_logs (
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

CREATE INDEX IF NOT EXISTS idx_audit_tenant_time ON query_audit_logs (tenant_id, user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_status_time ON query_audit_logs (status, created_at DESC);
