from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import pytest
from pydantic import ValidationError

from semantic_layer.config import Settings
from semantic_layer.storage.migrations import (
    MigrationChecksumError,
    MigrationFile,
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


def _render_sql(query: Any) -> str:
    if hasattr(query, "as_string"):
        return str(query.as_string(None))
    return str(query)


@dataclass
class FakeCursor:
    conn: FakeConnection
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: Any, params: Any = None) -> None:
        sql_text = _render_sql(query)
        self.conn.executed.append((sql_text, params))

        normalized = " ".join(sql_text.split())
        if "SELECT version, checksum_sha256 FROM schema_migrations" in normalized:
            self._rows = list(self.conn.db.applied_migrations.items())
        elif "INSERT INTO schema_migrations" in normalized:
            version, checksum = params
            self.conn.db.applied_migrations[version] = checksum
            self._rows = []
        elif "FROM pg_inherits" in normalized or "pg_class" in normalized:
            self._rows = [(name,) for name in sorted(self.conn.db.partitions)]
        elif normalized.startswith('CREATE TABLE IF NOT EXISTS "admin_audit_events_'):
            name = normalized.split('"')[1]
            self.conn.db.partitions.add(name)
            self._rows = []
        elif normalized.startswith("CREATE TABLE IF NOT EXISTS admin_audit_events_"):
            name = normalized.split()[5]
            self.conn.db.partitions.add(name)
            self._rows = []
        elif normalized.startswith('DROP TABLE IF EXISTS "admin_audit_events_'):
            name = normalized.split('"')[1]
            self.conn.db.partitions.discard(name)
            self._rows = []
        elif normalized.startswith("DROP TABLE IF EXISTS admin_audit_events_"):
            name = normalized.split()[4]
            self.conn.db.partitions.discard(name)
            self._rows = []
        elif normalized.startswith('CREATE TABLE IF NOT EXISTS "query_audit_logs_'):
            name = normalized.split('"')[1]
            self.conn.db.partitions.add(name)
            self._rows = []
        elif normalized.startswith("CREATE TABLE IF NOT EXISTS query_audit_logs_"):
            name = normalized.split()[5]
            self.conn.db.partitions.add(name)
            self._rows = []
        elif normalized.startswith('DROP TABLE IF EXISTS "query_audit_logs_'):
            name = normalized.split('"')[1]
            self.conn.db.partitions.discard(name)
            self._rows = []
        elif normalized.startswith("DROP TABLE IF EXISTS query_audit_logs_"):
            name = normalized.split()[4]
            self.conn.db.partitions.discard(name)
            self._rows = []
        else:
            self._rows = []

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class FakeConnection:
    db: FakeMetadataDB
    executed: list[tuple[str, Any]] = field(default_factory=list)
    transaction_count: int = 0

    def cursor(self) -> FakeCursor:
        return FakeCursor(conn=self)

    @asynccontextmanager
    async def transaction(self):
        self.transaction_count += 1
        snapshot = dict(self.db.applied_migrations)
        try:
            yield self
        except Exception:
            self.db.applied_migrations = snapshot
            raise


@dataclass
class FakePool:
    db: FakeMetadataDB

    @asynccontextmanager
    async def connection(self):
        conn = FakeConnection(db=self.db)
        self.db.connections.append(conn)
        yield conn


@dataclass
class FakeMetadataDB:
    applied_migrations: dict[str, str] = field(default_factory=dict)
    partitions: set[str] = field(default_factory=set)
    connections: list[FakeConnection] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.pool = FakePool(db=self)

    @property
    def all_executed(self) -> list[tuple[str, Any]]:
        return [item for conn in self.connections for item in conn.executed]


def test_settings_spec06_defaults_and_role_parsing() -> None:
    defaults = _base_settings()
    assert defaults.master_key_id == "v1"
    assert defaults.master_keys_json is None
    assert defaults.auto_migrate is False
    assert defaults.admin_roles == ("admin", "semantic_admin")
    assert defaults.platform_admin_roles == ("platform_admin",)
    assert defaults.warehouse_pool_min_size == 1
    assert defaults.warehouse_pool_max_size == 20
    assert defaults.warehouse_acquire_timeout_sec == 3.0
    assert defaults.audit_queue_maxsize == 10_000
    assert defaults.audit_batch_size == 500
    assert defaults.audit_flush_interval_sec == 2.0
    assert defaults.audit_retention_days == 30
    assert defaults.admin_audit_retention_days == 365
    assert defaults.trusted_proxy_ips == ()
    assert defaults.tenant_delegable_roles == ("viewer", "analyst", "auditor", "admin", "semantic_admin")
    assert defaults.otel_service_name == "semantic-layer"
    assert defaults.otel_exporter_otlp_endpoint is None

    cfg = _base_settings(
        admin_roles="admin, semantic_admin, ops_admin",
        platform_admin_roles='["platform_admin", "super_admin"]',
        trusted_proxy_ips="10.0.0.0/8,192.0.2.1",
        master_key_id="v2",
        master_keys_json='{"v1":"AAAA","v2":"BBBB"}',
        auto_migrate=True,
        audit_retention_days=90,
        otel_exporter_otlp_endpoint="http://otel-collector:4318/v1/traces",
    )
    assert cfg.admin_roles == ("admin", "semantic_admin", "ops_admin")
    assert cfg.platform_admin_roles == ("platform_admin", "super_admin")
    assert cfg.trusted_proxy_ips == ("10.0.0.0/8", "192.0.2.1/32")
    assert cfg.master_key_id == "v2"
    assert cfg.master_keys_json is not None
    assert cfg.auto_migrate is True
    assert cfg.audit_retention_days == 90
    assert cfg.otel_exporter_otlp_endpoint == "http://otel-collector:4318/v1/traces"


def test_settings_spec06_validation_bounds() -> None:
    with pytest.raises(ValidationError):
        _base_settings(audit_retention_days=0)
    with pytest.raises(ValidationError):
        _base_settings(warehouse_pool_max_size=0)
    with pytest.raises(ValidationError):
        _base_settings(warehouse_acquire_timeout_sec=0)
    with pytest.raises(ValidationError):
        _base_settings(audit_queue_maxsize=0)
    with pytest.raises(ValidationError):
        _base_settings(audit_batch_size=0)
    with pytest.raises(ValidationError):
        _base_settings(audit_flush_interval_sec=0)
    with pytest.raises(ValidationError):
        _base_settings(admin_roles="[bad-json")
    with pytest.raises(ValidationError):
        _base_settings(trusted_proxy_ips="not-an-ip")


def test_discover_initial_migration_sql() -> None:
    migrations = discover_migrations()
    assert len(migrations) >= 1
    first = migrations[0]
    assert isinstance(first, MigrationFile)
    assert first.version == "001_initial_schema"
    assert first.checksum_sha256 == hashlib.sha256(first.sql.encode("utf-8")).hexdigest()

    sql_text = first.sql
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql_text
    assert "CREATE EXTENSION IF NOT EXISTS pg_trgm;" in sql_text
    assert "CREATE TABLE IF NOT EXISTS schema_migrations" in sql_text
    assert "CREATE TABLE IF NOT EXISTS datasources" in sql_text
    assert "CREATE TABLE IF NOT EXISTS schema_snapshots" in sql_text
    assert "CREATE TABLE IF NOT EXISTS domains" in sql_text
    assert "CREATE TABLE IF NOT EXISTS model_versions" in sql_text
    assert "CREATE TABLE IF NOT EXISTS semantic_assets" in sql_text
    assert "CREATE TABLE IF NOT EXISTS query_audit_logs" in sql_text
    assert "tenant_id" in sql_text
    assert "embedding           VECTOR(1024)" in sql_text or "embedding VECTOR(1024)" in " ".join(sql_text.split())
    assert "WHERE embedding IS NOT NULL" in sql_text
    assert "PARTITION BY RANGE (created_at)" in sql_text
    assert "datasource_name" in sql_text
    assert "'rate_limited'" in sql_text

    # Verify semicolon splitting produces clean non-empty SQL statements
    statements = [stmt.strip() for stmt in sql_text.split(";") if stmt.strip()]
    assert len(statements) == 16
    for stmt in statements:
        non_comment = [
            line for line in stmt.splitlines() if line.strip() and not line.strip().startswith("--")
        ]
        assert non_comment and non_comment[0].startswith("CREATE ")


def test_discover_migrations_sorts_deterministically(tmp_path: Path) -> None:
    (tmp_path / "002_second.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "001_first.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "README.md").write_text("ignore", encoding="utf-8")

    migrations = discover_migrations(tmp_path)
    assert [m.version for m in migrations] == ["001_first", "002_second"]


def test_monthly_partition_bounds_wraps_year_end() -> None:
    start, end, suffix = monthly_partition_bounds(datetime(2026, 12, 16, 14, 30, tzinfo=UTC))
    assert suffix == "2026_12"
    assert start == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)

    start_jan, end_jan, suffix_jan = monthly_partition_bounds(datetime(2026, 1, 5, tzinfo=UTC))
    assert suffix_jan == "2026_01"
    assert start_jan == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert end_jan == datetime(2026, 2, 1, 0, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_migration_runner_applies_skips_and_detects_checksum_drift(
    tmp_path: Path,
) -> None:
    m1_path = tmp_path / "001_init.sql"
    m2_path = tmp_path / "002_idx.sql"
    m1_path.write_text("CREATE TABLE IF NOT EXISTS t1 (id INT);", encoding="utf-8")
    m2_path.write_text("CREATE TABLE IF NOT EXISTS t2 (id INT);", encoding="utf-8")

    db = FakeMetadataDB()
    runner = MigrationRunner(meta_db=db, migrations_dir=tmp_path)  # type: ignore[arg-type]

    applied = await runner.apply_pending()
    assert applied == ["001_init", "002_idx"]
    assert set(db.applied_migrations.keys()) == {"001_init", "002_idx"}
    assert any(conn.transaction_count >= 2 for conn in db.connections)

    # Re-running skips already applied migrations
    applied_again = await runner.apply_pending()
    assert applied_again == []

    # Modifying an already-applied migration raises MigrationChecksumError
    m1_path.write_text("CREATE TABLE IF NOT EXISTS t1 (id BIGINT);", encoding="utf-8")
    with pytest.raises(MigrationChecksumError, match="001_init"):
        await runner.apply_pending()


@pytest.mark.asyncio
async def test_migration_runner_partition_creation_and_expiration() -> None:
    db = FakeMetadataDB(
        partitions={
            "query_audit_logs_2026_09",
            "query_audit_logs_2026_10",
            "query_audit_logs_2026_11",
            "query_audit_logs_2026_12",
        }
    )
    runner = MigrationRunner(meta_db=db)  # type: ignore[arg-type]

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    created = await runner.ensure_monthly_partitions(months_ahead=2, now=now)
    assert created == [
        "query_audit_logs_2026_12",
        "query_audit_logs_2027_01",
        "query_audit_logs_2027_02",
    ]
    assert "query_audit_logs_2027_01" in db.partitions
    assert "query_audit_logs_2027_02" in db.partitions
    executed_sql = "\n".join(sql for sql, _ in db.all_executed)
    assert "PARTITION OF query_audit_logs" in executed_sql
    assert "2026-12-01" in executed_sql
    assert "2027-01-01" in executed_sql
    assert "2027-03-01" in executed_sql

    dropped = await runner.drop_expired_partitions(retention_days=30, now=now)
    assert dropped == ["query_audit_logs_2026_09", "query_audit_logs_2026_10"]
    assert "query_audit_logs_2026_09" not in db.partitions
    assert "query_audit_logs_2026_10" not in db.partitions
    assert "query_audit_logs_2026_11" in db.partitions
    assert "query_audit_logs_2026_12" in db.partitions
