# Spec 06 — Storage, Connection Pooling, Admin Control Plane & Operations Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Deliver the complete PostgreSQL persistence layer, ordered SQL migrations, AES-256-GCM credentialed per-datasource warehouse pool manager, batched schema crawler, synchronous transactional model publisher, Admin Control-Plane REST endpoints + `semanticctl` CLI, async audit logging with partition retention, Prometheus/OpenTelemetry observability, and live lifespan wiring in `main.py`.

**Architecture:** Metadata persistence uses `MetadataDB` (`psycopg_pool.AsyncConnectionPool`) with ordered raw SQL migrations (`schema_migrations`), while warehouse query execution uses `DatasourcePoolManager` (`WarehouseAdapterResolver`) managing isolated per-datasource async pools (`psycopg_pool.AsyncConnectionPool` for PostgreSQL, `asyncmy.Pool` for MySQL/Doris) plus reserved control slots for cancellation. Admin operations run behind `require_admin_caller` RBAC + tenant scoping, tool audit records flow through a bounded non-blocking `asyncio.Queue` into monthly partitioned `query_audit_logs`, and OpenTelemetry + Prometheus wrap `auth -> retrieval -> compile -> warehouse_exec`.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, psycopg3 / `psycopg_pool`, `asyncmy`, `cryptography` (AES-256-GCM), `httpx`, `typer`, `prometheus-client`, `opentelemetry-api` / `opentelemetry-sdk`, `structlog`, `pytest` + `pytest-asyncio`, `ruff`.

---

### Task 1: Configuration Extensions, Ordered SQL Migrations & Partition Lifecycle

**Files:**
- Modify: `src/semantic_layer/config.py:18-77`
- Create: `src/semantic_layer/storage/migrations/001_initial_schema.sql`
- Create: `src/semantic_layer/storage/migrations.py`
- Test: `tests/unit/test_migrations.py`

**Step 1: Write the failing test**

Create `tests/unit/test_migrations.py` testing:
1. `Settings` accepts `admin_roles`, `platform_admin_roles`, `auto_migrate`, `audit_retention_days`, `audit_queue_maxsize`, `audit_batch_size`, `audit_flush_interval_sec`, `warehouse_pool_min_size`, `warehouse_pool_max_size`, `warehouse_acquire_timeout_sec`, `master_key_id`, `master_keys_json`, `otel_service_name`, `otel_exporter_otlp_endpoint`, and parses comma-separated or JSON role strings via `parse_role_list`.
2. `discover_migrations()` returns `[("001_initial_schema", sql, sha256)]` in deterministic sorted order and `001_initial_schema.sql` defines `schema_migrations`, `datasources` (with `tenant_id`), `schema_snapshots`, `domains` (with `tenant_id`), `model_versions`, `semantic_assets` (nullable `embedding`, partial HNSW index `WHERE embedding IS NOT NULL`), and partitioned `query_audit_logs` (with `datasource_name` and `'rate_limited'` in status `CHECK`).
3. `MigrationRunner.apply_pending()` applies unapplied migrations in a single transaction per file, skips matching already-applied migrations, raises `MigrationChecksumError` if an applied migration file changed, and `ensure_monthly_partitions()` + `drop_expired_partitions()` issue deterministic `CREATE TABLE IF NOT EXISTS ... PARTITION OF query_audit_logs` / `DROP TABLE IF EXISTS` SQL for monthly cutoffs.

```python
from datetime import UTC, datetime
from pathlib import Path

import pytest

from semantic_layer.config import Settings
from semantic_layer.storage.migrations import (
    MigrationChecksumError,
    MigrationRunner,
    discover_migrations,
    monthly_partition_bounds,
)


def _base_settings(**overrides: object) -> Settings:
    return Settings(
        meta_db_dsn="postgresql://user:pass@localhost:5432/meta",
        master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        **overrides,
    )


def test_settings_spec06_defaults_and_role_parsing() -> None:
    cfg = _base_settings(
        admin_roles="admin, semantic_admin",
        platform_admin_roles='["platform_admin"]',
    )
    assert cfg.admin_roles == ("admin", "semantic_admin")
    assert cfg.platform_admin_roles == ("platform_admin",)
    assert cfg.audit_retention_days == 30
    assert cfg.warehouse_pool_max_size == 20
    assert cfg.audit_queue_maxsize == 10_000


def test_discover_initial_migration_sql() -> None:
    migrations = discover_migrations()
    assert len(migrations) >= 1
    first = migrations[0]
    assert first.version == "001_initial_schema"
    assert "CREATE TABLE IF NOT EXISTS datasources" in first.sql
    assert "tenant_id" in first.sql
    assert "WHERE embedding IS NOT NULL" in first.sql
    assert "'rate_limited'" in first.sql
    assert "datasource_name" in first.sql


def test_monthly_partition_bounds_wraps_year_end() -> None:
    start, end, suffix = monthly_partition_bounds(datetime(2026, 12, 16, tzinfo=UTC))
    assert suffix == "2026_12"
    assert start == datetime(2026, 12, 1, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, tzinfo=UTC)
```

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_migrations.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.storage.migrations'`.

**Step 3: Implement minimal config, DDL SQL, and `MigrationRunner`**

- Extend `src/semantic_layer/config.py`: add `master_key_id`, `master_keys_json`, `auto_migrate`, `admin_roles`, `platform_admin_roles`, `warehouse_pool_min_size`, `warehouse_pool_max_size`, `warehouse_acquire_timeout_sec`, `audit_queue_maxsize`, `audit_batch_size`, `audit_flush_interval_sec`, `audit_retention_days`, `otel_service_name`, `otel_exporter_otlp_endpoint`, and include `admin_roles`, `platform_admin_roles` in `parse_role_list`.
- Add `src/semantic_layer/storage/migrations/001_initial_schema.sql` with idempotent `CREATE EXTENSION IF NOT EXISTS`, `CREATE TABLE IF NOT EXISTS`, partial HNSW vector index, GIN indexes, and monthly partitioned `query_audit_logs`.
- Create `src/semantic_layer/storage/migrations.py` with `MigrationFile`, `MigrationChecksumError`, `discover_migrations()`, `monthly_partition_bounds()`, and `MigrationRunner(meta_db)` implementing `apply_pending()`, `ensure_monthly_partitions(months_ahead=2, now=None)`, and `drop_expired_partitions(retention_days, now=None)`.

**Step 4: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_migrations.py -v && .venv/bin/ruff check src/semantic_layer/config.py src/semantic_layer/storage/migrations.py tests/unit/test_migrations.py`
Expected: PASS and `All checks passed!`.

**Step 5: Commit**

```bash
git add src/semantic_layer/config.py src/semantic_layer/storage/migrations/001_initial_schema.sql src/semantic_layer/storage/migrations.py tests/unit/test_migrations.py
git commit -m "feat: add Spec 06 settings, initial PG16 migration SQL, and MigrationRunner"
```

---

### Task 2: Warehouse Async Drivers, Encrypted Datasource Store & `DatasourcePoolManager`

**Files:**
- Modify: `src/semantic_layer/auth/crypto.py:1-48` (`CredentialCipher.from_settings`, `encrypt`/`decrypt` helpers)
- Modify: `src/semantic_layer/execution/drivers/__init__.py`
- Create: `src/semantic_layer/execution/drivers/postgres.py`
- Create: `src/semantic_layer/execution/drivers/mysql.py`
- Create: `src/semantic_layer/storage/datasources.py` (`DatasourceRecord`, `DatasourceCreateInput`, `DatasourceUpdateInput`, `PostgresDatasourceStore`)
- Create: `src/semantic_layer/execution/pool_manager.py` (`DatasourcePoolManager` implementing `WarehouseAdapterResolver`, `test_datasource_connection`)
- Test: `tests/unit/test_pool_manager.py`

**Step 1: Write the failing test**

Create `tests/unit/test_pool_manager.py` covering:
1. `CredentialCipher.from_settings(cfg)` builds multi-key ring (`master_key_id` + optional `master_keys_json`) and decrypts ciphertext with matching `datasource_id` AAD, failing on wrong AAD or unknown `kid`.
2. `PostgresDatasourceStore.create / get / update / delete / rotate_keys` encrypts passwords using `CredentialCipher` with `AAD=str(record.id).encode()` and exposes `dsn_version` (config hash) without leaking plaintext credentials in serialized public models.
3. `DatasourcePoolManager.resolve_adapter(datasource_name)` lazily opens a pool (`max_size=cfg.warehouse_pool_max_size`), caches by `(datasource_id, config_hash)`, exposes a reserved control cancellation interface, swaps pools and gracefully drains the prior pool when `config_hash` changes or datasource is invalidated/deleted, tracks in-use connection gauge deltas, and executes `test_datasource_connection()` verifying `<=5s` ping + `strict_readonly_check(grants)`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_pool_manager.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.storage.datasources'`.

**Step 3: Implement drivers, datasource store, and pool manager**

- Add `CredentialCipher.from_settings(settings)` in `src/semantic_layer/auth/crypto.py` (supporting `master_key`, `master_key_id`, `master_keys_json`) and DSN/password string helpers.
- Implement `PostgresWarehouseAdapter` in `src/semantic_layer/execution/drivers/postgres.py` (`execute`, `begin_read_only`, `get_grants`, `get_backend_id`, `cancel` via separate control connection `pg_cancel_backend(%s)`).
- Implement `MySqlWarehouseAdapter` in `src/semantic_layer/execution/drivers/mysql.py` (`execute`, `get_grants` via `SHOW GRANTS FOR CURRENT_USER()`, `get_backend_id` via `connection.thread_id()` / `SELECT CONNECTION_ID()`, `cancel` via separate control connection `KILL QUERY <id>`).
- Implement `PostgresDatasourceStore` in `src/semantic_layer/storage/datasources.py` with full CRUD + `rotate_keys()` re-encrypting rows from older `secret_kid` to `cipher.active_kid`.
- Implement `DatasourcePoolManager` in `src/semantic_layer/execution/pool_manager.py` implementing `WarehouseAdapterResolver.resolve_adapter(datasource)`, `invalidate(datasource_name)`, `close_all()`, graceful background drain of superseded pools, and `test_datasource_connection()`.

**Step 4: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_pool_manager.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS and `All checks passed!`.

**Step 5: Commit**

```bash
git add src/semantic_layer/auth/crypto.py src/semantic_layer/execution/drivers/ src/semantic_layer/storage/datasources.py src/semantic_layer/execution/pool_manager.py tests/unit/test_pool_manager.py
git commit -m "feat: add warehouse drivers, encrypted datasource store, and DatasourcePoolManager"
```

---

### Task 3: Batched Schema Crawler (`FR-102`), Synchronous Model Publisher & `PostgresEnumSampleStore`

**Files:**
- Modify: `src/semantic_layer/retrieval/search.py:102-123` (add `AND sa.embedding IS NOT NULL` in `vec_candidates`)
- Create: `src/semantic_layer/storage/crawler.py` (`SchemaCrawler`, `CrawledTableSnapshot`)
- Create: `src/semantic_layer/storage/enum_store.py` (`PostgresEnumSampleStore` implementing `EnumSampleStore`)
- Create: `src/semantic_layer/storage/publisher.py` (`ModelPublisher`, `PublishResult`)
- Test: `tests/unit/test_crawler_and_publisher.py`

**Step 1: Write the failing test**

Create `tests/unit/test_crawler_and_publisher.py` testing:
1. `SchemaCrawler.crawl(datasource_name, schemas)` issues single-batch `pg_catalog` (PG), `information_schema` (MySQL), and bounded `asyncio.Semaphore(8)` `SHOW PARTITIONS` (Doris) queries and upserts `schema_snapshots` in one metadata DB transaction.
2. `ModelPublisher.publish(domain, files, created_by, tenant_id=None)` runs `StaticModelValidator`, returns structured line-numbered errors (`ValidationResult`) on failure without touching DB, compiles `DomainIR`, calls `extract_semantic_assets` (attaching Tier-1 `enum_values` inside `metadata_json`), computes embeddings *before* opening the DB write transaction, falls back gracefully to `embedding=None` + warning when `EmbeddingClient` fails/returns `None`, acquires `pg_advisory_xact_lock(hashtext(domain))`, archives previous published version, inserts `model_versions` + `semantic_assets`, updates `domains.published_version_id`, and executes `SELECT pg_notify(%s, %s)`.
3. `ModelPublisher.export_domain(domain)` returns the stored lossless `yaml_bundle` for the published domain.
4. `PostgresEnumSampleStore.get_samples(domain=..., entity=..., dimension=...)` queries `semantic_assets.metadata_json` for the domain's active `published_version_id` and extracts cached `enum_values`.
5. `PostgresSemanticAssetStore.build_search_sql(..., query_embedding=[...])` filters `AND sa.embedding IS NOT NULL` in `vec_candidates`.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_crawler_and_publisher.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.storage.crawler'`.

**Step 3: Implement crawler, enum sample store, publisher, and `vec_candidates` null guard**

- Add `AND sa.embedding IS NOT NULL` in `src/semantic_layer/retrieval/search.py` `vec_candidates`.
- Implement `SchemaCrawler` in `src/semantic_layer/storage/crawler.py`.
- Implement `PostgresEnumSampleStore` in `src/semantic_layer/storage/enum_store.py`.
- Implement `ModelPublisher` in `src/semantic_layer/storage/publisher.py` (reusing `extract_semantic_assets`, `load_yaml_bundle`, `StaticModelValidator`, `build_domain_ir`, `EmbeddingClient`).

**Step 4: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_crawler_and_publisher.py tests/unit/test_hybrid_search.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS and `All checks passed!`.

**Step 5: Commit**

```bash
git add src/semantic_layer/retrieval/search.py src/semantic_layer/storage/crawler.py src/semantic_layer/storage/enum_store.py src/semantic_layer/storage/publisher.py tests/unit/test_crawler_and_publisher.py
git commit -m "feat: add batched schema crawler, synchronous transactional publisher, and PostgresEnumSampleStore"
```

---

### Task 4: Async Audit Writer, Audit Query Store & Admin RBAC Dependencies

**Files:**
- Modify: `src/semantic_layer/service/agent_service.py:216-248, 760-850` (add optional `compiled_sql: str | None = None` on `AuditEvent` and pass `compiled.sql`)
- Create: `src/semantic_layer/storage/audit.py` (`AsyncPostgresAuditSink`, `PostgresAuditQueryStore`, `AuditQueryFilter`, `AuditQueryPage`)
- Create: `src/semantic_layer/auth/admin.py` (`require_admin_caller`, `is_platform_admin`, `assert_tenant_access`)
- Test: `tests/unit/test_audit_and_admin_auth.py`

**Step 1: Write the failing test**

Create `tests/unit/test_audit_and_admin_auth.py` verifying:
1. `AsyncPostgresAuditSink(meta_db, queue_maxsize=2, batch_size=500, flush_interval_sec=2.0)`:
   - Non-blocking `record()` drops overflow events when queue is full and increments `AUDIT_DROPPED_TOTAL`.
   - Background worker flushes on batch threshold (`batch_size`) or interval (`flush_interval_sec`) into `query_audit_logs` with `compiled_sql` and `datasource_name`.
   - `await sink.stop(timeout=5.0)` drains all remaining queued events before completing.
2. `PostgresAuditQueryStore.query_logs(...)` applies tenant isolation (for non-platform admins, forces `tenant_id == caller.tenant_id`), filters by `user_id`, `status`, `query_id`, `start_time`, `end_time` with limit/offset pagination, and masks `compiled_sql = None` when `not caller.can_view_compiled_sql`.
3. `require_admin_caller` returns `403` when caller lacks any role in `admin_roles | platform_admin_roles`, allows tenant admins matching `admin_roles`, and `assert_tenant_access` allows platform admins across tenants while raising `403 TENANT_FORBIDDEN` on cross-tenant resource access.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_audit_and_admin_auth.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.storage.audit'`.

**Step 3: Implement `AuditEvent.compiled_sql`, `AsyncPostgresAuditSink`, `PostgresAuditQueryStore`, and `auth/admin.py`**

- Update `AuditEvent` in `src/semantic_layer/service/agent_service.py` to add `compiled_sql: str | None = None` and record `compiled.sql` in `execute_semantic_query` audit emissions.
- Create `src/semantic_layer/storage/audit.py` with bounded `asyncio.Queue`, background flusher task, graceful drain on `stop()`, batch `INSERT INTO query_audit_logs (...)`, and paginated `PostgresAuditQueryStore`.
- Create `src/semantic_layer/auth/admin.py` with `require_admin_caller`, `is_platform_admin`, `assert_tenant_access`.

**Step 4: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_audit_and_admin_auth.py tests/unit/test_agent_service.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS and `All checks passed!`.

**Step 5: Commit**

```bash
git add src/semantic_layer/service/agent_service.py src/semantic_layer/storage/audit.py src/semantic_layer/auth/admin.py tests/unit/test_audit_and_admin_auth.py
git commit -m "feat: add AsyncPostgresAuditSink, paginated audit query store, and Admin RBAC dependencies"
```

---

### Task 5: Admin Control-Plane REST Router & `semanticctl` CLI Commands

**Files:**
- Modify: `src/semantic_layer/api/admin_router.py:1-15`
- Modify: `src/semantic_layer/cli/semanticctl.py:78-123`
- Test: `tests/unit/test_admin_router_and_cli.py`

**Step 1: Write the failing test**

Create `tests/unit/test_admin_router_and_cli.py` covering:
1. Admin REST endpoints (using FastAPI `TestClient` with JWT/HMAC caller fixtures & mock stores):
   - Unauthenticated / non-admin caller gets `401` / `403`.
   - Tenant-admin isolation: cannot `test`, `crawl`, `update`, `delete`, `export` another tenant's datasource/domain (`403`), whereas `platform_admin` succeeds.
   - `POST /api/v1/admin/datasources`, `GET /api/v1/admin/datasources`, `PUT /api/v1/admin/datasources/{id}`, `DELETE /api/v1/admin/datasources/{id}` (never exposing encrypted secrets or plaintext passwords).
   - `POST /api/v1/admin/datasources/{id}/test` returns connectivity/latency & `strict_readonly_check` status (`400`/`422` if mutating grants detected).
   - `POST /api/v1/admin/datasources/{id}/crawl` returns crawled table count & snapshot summary.
   - `POST /api/v1/admin/models/{domain}/validate` returns `{valid, issues}` with line numbers.
   - `POST /api/v1/admin/models/{domain}/publish` (plus `PUT` alias) returns `200` with `version_num`, `checksum_sha256`, `warnings`, or `422` on validation failure.
   - `GET /api/v1/admin/models/{domain}/export` returns `{domain, version_num, files}` canonical YAML map.
   - `GET /api/v1/admin/audit/queries` returns paginated logs with `compiled_sql` masked when `hide_sql_roles` applies.
2. `semanticctl` commands (`typer.testing.CliRunner`):
   - `semanticctl db migrate` / `semanticctl db maintain` / `semanticctl rotate-keys` invoke `MigrationRunner` / `PostgresDatasourceStore.rotate_keys()`.
   - `semanticctl apply`, `semanticctl export`, `semanticctl crawl` perform real `httpx` requests against Admin REST endpoints (verified with `httpx.MockTransport`) and exit non-zero on API error.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_admin_router_and_cli.py -v`
Expected: FAIL (`404 Not Found` on admin endpoints / missing CLI subcommands).

**Step 3: Implement Admin router & `semanticctl` commands**

- Replace stub in `src/semantic_layer/api/admin_router.py` with Pydantic request/response schemas and handlers for datasources CRUD/`test`/`crawl`, models `validate`/`publish`/`export`, and `audit/queries`, all gated by `Depends(require_admin_caller)`.
- Update `src/semantic_layer/cli/semanticctl.py` to add `db` Typer subcommand group (`migrate`, `maintain`), `rotate-keys`, and complete `apply`, `export`, and `crawl` using `httpx.Client` + `--token` / `SL_ADMIN_TOKEN`.

**Step 4: Run tests and lint**

Run: `.venv/bin/pytest tests/unit/test_admin_router_and_cli.py -v && .venv/bin/ruff check src/ tests/`
Expected: PASS and `All checks passed!`.

**Step 5: Commit**

```bash
git add src/semantic_layer/api/admin_router.py src/semantic_layer/cli/semanticctl.py tests/unit/test_admin_router_and_cli.py
git commit -m "feat: implement Admin Control-Plane REST endpoints and semanticctl db/publish/crawl commands"
```

---

### Task 6: Observability (`observability.py`), OpenTelemetry Spans & `main.py` Live Lifespan Wiring

**Files:**
- Modify: `src/semantic_layer/observability.py:1-40`
- Modify: `src/semantic_layer/execution/executor.py` (record `WAREHOUSE_EXEC_DURATION_SECONDS` / timeout guardrail block)
- Modify: `src/semantic_layer/service/agent_service.py` (emit OTel spans `retrieval`, `compile`, `warehouse_exec` + `GUARDRAIL_BLOCKS_TOTAL` labels `rls`/`ast`/`partition`/`timeout`)
- Modify: `src/semantic_layer/api/agent_router.py` & `src/semantic_layer/api/mcp_server.py` (propagate `X-Trace-Id` response header + `auth` span)
- Modify: `src/semantic_layer/main.py:43-188`
- Test: `tests/unit/test_observability_and_app_wiring.py`

**Step 1: Write the failing test**

Create `tests/unit/test_observability_and_app_wiring.py` verifying:
1. `observability.py` exports all Spec 06 metrics: `TOOL_CALLS_TOTAL`, `COMPILE_DURATION_SECONDS`, `RETRIEVAL_DURATION_SECONDS`, `WAREHOUSE_EXEC_DURATION_SECONDS`, `GUARDRAIL_BLOCKS_TOTAL`, `POOL_IN_USE_CONNECTIONS`, `AUDIT_DROPPED_TOTAL`, and `/metrics` renders them.
2. `init_tracing()` configures an in-process OpenTelemetry `TracerProvider` (no network dependency when `otel_exporter_otlp_endpoint` is unset) and `AgentToolService.execute_semantic_query` + HTTP requests emit `retrieval`, `compile`, `warehouse_exec` spans carrying `sl.trace_id == caller.trace_id` while setting `X-Trace-Id` HTTP response header.
3. Guardrail blocks (`RLS_CONTEXT_MISSING`, `AST_SECURITY_VIOLATION`, `PARTITION_RANGE_EXCEEDED`, `QUERY_TIMEOUT`) increment `sl_guardrail_blocks_total{rule=...}`.
4. `create_app` lifespan wires live `CredentialCipher`, `PostgresDatasourceStore`, `DatasourcePoolManager`, `PostgresEnumSampleStore`, `AsyncPostgresAuditSink`, `ModelPublisher`, `SchemaCrawler`, and `PostgresAuditQueryStore`, runs `MigrationRunner.apply_pending()` when `auto_migrate=True`, passes `adapter_resolver`, `audit_sink`, and `sample_store` into `AgentToolService`, and drains `audit_sink` + closes `pool_manager` cleanly on shutdown.

**Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/unit/test_observability_and_app_wiring.py -v`
Expected: FAIL with `ImportError` for missing metrics / `init_tracing` / unwired lifespan services.

**Step 3: Implement observability metrics, OTel spans, and live `main.py` wiring**

- Expand `src/semantic_layer/observability.py` with the 4 missing Prometheus metrics, `init_tracing(service_name, otlp_endpoint=None)` (supporting optional OTLP HTTP/JSON export via `httpx` span exporter when `otel_exporter_otlp_endpoint` is set, and quiet `TracerProvider` otherwise), and `trace_span()` helper.
- Instrument `AgentToolService` (`retrieval`, `compile`, `warehouse_exec` spans + `GUARDRAIL_BLOCKS_TOTAL`), `QueryExecutor` (`WAREHOUSE_EXEC_DURATION_SECONDS`), and HTTP middleware (`auth` span + `X-Trace-Id` response header).
- Update `src/semantic_layer/main.py` `_build_agent_service` and `lifespan` to instantiate and store all Spec 06 services in `app.state` (with `auto_migrate` support and ordered shutdown: `audit_sink.stop()` -> `pool_manager.close_all()` -> `ir_cache.stop()` -> `meta_db.close()`).

**Step 4: Run full unit test suite and lint**

Run: `.venv/bin/pytest tests/unit -q && .venv/bin/ruff check src/ tests/`
Expected: All unit tests pass (zero failures) and `All checks passed!`.

**Step 5: Commit**

```bash
git add src/semantic_layer/observability.py src/semantic_layer/execution/executor.py src/semantic_layer/service/agent_service.py src/semantic_layer/api/agent_router.py src/semantic_layer/api/mcp_server.py src/semantic_layer/main.py tests/unit/test_observability_and_app_wiring.py
git commit -m "feat: wire Spec 06 observability, OpenTelemetry tracing, and live storage/pool lifespan"
```
