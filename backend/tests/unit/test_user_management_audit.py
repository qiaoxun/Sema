from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Self

import pytest

from semantic_layer.storage.admin_audit import ensure_current_admin_audit_partition
from semantic_layer.storage.migrations import MigrationRunner


class _Cursor:
    def __init__(self, db: _Db) -> None:
        self.db = db
        self.rows: list[tuple[str]] = []
        self.row: tuple[Any, ...] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: Any, params: Any = None) -> None:
        sql_text = query.as_string(None) if hasattr(query, "as_string") else str(query)
        normalized = " ".join(sql_text.split())
        if normalized.startswith("SELECT pg_advisory_xact_lock"):
            self.row = (None,)
        elif normalized.startswith("SELECT date_trunc"):
            self.row = (datetime.now(UTC),)
        elif normalized.startswith("SELECT to_regclass"):
            self.row = (params[0] if params[0] in self.db.partitions else None,)
        elif "FROM pg_inherits" in normalized:
            self.rows = [(name,) for name in sorted(self.db.partitions)]
        elif normalized.startswith("CREATE TABLE IF NOT EXISTS"):
            self.db.partitions.add(normalized.split('"')[1])
            self.rows = []
        elif normalized.startswith("DROP TABLE IF EXISTS"):
            self.db.partitions.discard(normalized.split('"')[1])
            self.rows = []
        else:
            self.rows = []

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self.row

    async def fetchall(self) -> list[tuple[str]]:
        return self.rows


class _Connection:
    def __init__(self, db: _Db) -> None:
        self.db = db

    def cursor(self) -> _Cursor:
        return _Cursor(self.db)

    @asynccontextmanager
    async def transaction(self):
        yield self


class _Pool:
    def __init__(self, db: _Db) -> None:
        self.db = db

    @asynccontextmanager
    async def connection(self):
        yield _Connection(self.db)


class _Db:
    def __init__(self) -> None:
        self.partitions = {"admin_audit_events_2024_01", "query_audit_logs_2024_01"}
        self.pool = _Pool(self)


@pytest.mark.asyncio
async def test_admin_audit_partition_creation_and_retention_are_scoped() -> None:
    db = _Db()
    runner = MigrationRunner(db)  # type: ignore[arg-type]

    ensured = await runner.ensure_admin_audit_partitions(
        months_ahead=1, now=datetime(2026, 12, 18, tzinfo=UTC)
    )
    assert ensured == ["admin_audit_events_2026_12", "admin_audit_events_2027_01"]

    dropped = await runner.drop_expired_admin_audit_partitions(
        retention_days=365, now=datetime(2026, 12, 18, tzinfo=UTC)
    )
    assert dropped == ["admin_audit_events_2024_01"]
    assert "query_audit_logs_2024_01" in db.partitions


@pytest.mark.asyncio
async def test_admin_audit_write_path_creates_missing_current_partition() -> None:
    db = _Db()
    db.partitions.clear()
    await ensure_current_admin_audit_partition(db)  # type: ignore[arg-type]
    current_suffix = datetime.now(UTC).strftime("%Y_%m")
    assert f"admin_audit_events_{current_suffix}" in db.partitions
