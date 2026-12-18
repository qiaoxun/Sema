from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from psycopg import sql

from semantic_layer.storage.db import MetadataDB

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_PARTITION_NAME_RE = re.compile(r"^query_audit_logs_(\d{4})_(\d{2})$")
_ADMIN_PARTITION_NAME_RE = re.compile(r"^admin_audit_events_(\d{4})_(\d{2})$")


class MigrationChecksumError(RuntimeError):
    """Raised when an already-applied SQL migration file was modified."""


@dataclass(frozen=True, slots=True)
class MigrationFile:
    """Single ordered SQL migration file discovered on disk."""

    version: str
    path: Path
    sql: str
    checksum_sha256: str


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _validated_partition_name(name: str) -> str:
    match = _PARTITION_NAME_RE.fullmatch(name)
    if match is None:
        raise ValueError(f"Invalid audit partition name: {name!r}")
    month = int(match.group(2))
    if not 1 <= month <= 12:
        raise ValueError(f"Invalid month in audit partition name: {name!r}")
    return name


def discover_migrations(migrations_dir: Path | None = None) -> list[MigrationFile]:
    """Discover ordered *.sql migration files sorted deterministically by filename."""
    target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
    if not target_dir.exists():
        return []

    migrations: list[MigrationFile] = []
    for path in sorted(target_dir.glob("*.sql"), key=lambda p: p.name):
        if not path.is_file():
            continue
        sql_text = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()
        migrations.append(
            MigrationFile(
                version=path.stem,
                path=path,
                sql=sql_text,
                checksum_sha256=checksum,
            )
        )
    return migrations


def monthly_partition_bounds(dt: datetime) -> tuple[datetime, datetime, str]:
    """Compute [month_start, next_month_start) UTC bounds and YYYY_MM partition suffix."""
    dt_utc = _normalize_utc(dt)
    month_start = dt_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_start.month == 12:
        next_month_start = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month_start = month_start.replace(month=month_start.month + 1)
    suffix = f"{month_start.year:04d}_{month_start.month:02d}"
    return month_start, next_month_start, suffix


class MigrationRunner:
    """Applies ordered SQL migrations and manages monthly audit log partitions."""

    def __init__(
        self,
        meta_db: MetadataDB,
        migrations_dir: Path | None = None,
    ) -> None:
        self._db = meta_db
        self._migrations_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR

    async def apply_pending(self) -> list[str]:
        """Apply unapplied SQL migrations in deterministic order, one transaction per file."""
        migrations = discover_migrations(self._migrations_dir)
        applied_versions: list[str] = []

        async with self._db.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version         TEXT PRIMARY KEY,
                        checksum_sha256 TEXT NOT NULL,
                        applied_at      TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
                await cur.execute(
                    "SELECT version, checksum_sha256 FROM schema_migrations"
                )
                existing = {row[0]: row[1] for row in await cur.fetchall()}

            for migration in migrations:
                recorded_checksum = existing.get(migration.version)
                if recorded_checksum is not None:
                    if recorded_checksum != migration.checksum_sha256:
                        raise MigrationChecksumError(
                            f"Migration '{migration.version}' checksum mismatch: "
                            f"expected {recorded_checksum}, got {migration.checksum_sha256}"
                        )
                    continue

                async with conn.transaction(), conn.cursor() as cur:
                    await cur.execute(migration.sql)
                    await cur.execute(
                        """
                        INSERT INTO schema_migrations (version, checksum_sha256)
                        VALUES (%s, %s)
                        """,
                        (migration.version, migration.checksum_sha256),
                    )
                applied_versions.append(migration.version)

        return applied_versions

    async def ensure_monthly_partitions(
        self,
        months_ahead: int = 2,
        now: datetime | None = None,
    ) -> list[str]:
        """Create monthly query_audit_logs partitions for current month + months_ahead."""
        if months_ahead < 0:
            raise ValueError("months_ahead must be >= 0")

        base = _normalize_utc(now or datetime.now(UTC))
        ensured: list[str] = []

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            for offset in range(months_ahead + 1):
                total_months = (base.year * 12 + (base.month - 1)) + offset
                year, month_zero = divmod(total_months, 12)
                target = datetime(year, month_zero + 1, 1, tzinfo=UTC)
                start, end, suffix = monthly_partition_bounds(target)
                partition_name = _validated_partition_name(f"query_audit_logs_{suffix}")
                stmt = sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {} PARTITION OF query_audit_logs "
                    "FOR VALUES FROM ({}) TO ({})"
                ).format(
                    sql.Identifier(partition_name),
                    sql.Literal(start.strftime("%Y-%m-%dT%H:%M:%SZ")),
                    sql.Literal(end.strftime("%Y-%m-%dT%H:%M:%SZ")),
                )
                await cur.execute(stmt)
                ensured.append(partition_name)

        return ensured

    async def drop_expired_partitions(
        self,
        retention_days: int = 30,
        now: datetime | None = None,
    ) -> list[str]:
        """Drop monthly query_audit_logs partitions whose upper bound <= retention cutoff."""
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1")

        now_utc = _normalize_utc(now or datetime.now(UTC))
        cutoff = now_utc - timedelta(days=retention_days)
        dropped: list[str] = []

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT c.relname
                FROM pg_inherits i
                JOIN pg_class c ON c.oid = i.inhrelid
                JOIN pg_class p ON p.oid = i.inhparent
                WHERE p.relname = 'query_audit_logs'
                ORDER BY c.relname ASC
                """
            )
            rows = await cur.fetchall()

            for (relname,) in rows:
                match = _PARTITION_NAME_RE.fullmatch(str(relname))
                if match is None:
                    continue
                year = int(match.group(1))
                month = int(match.group(2))
                if not 1 <= month <= 12:
                    continue
                _, month_end, _ = monthly_partition_bounds(
                    datetime(year, month, 1, tzinfo=UTC)
                )
                if month_end <= cutoff:
                    partition_name = _validated_partition_name(str(relname))
                    stmt = sql.SQL("DROP TABLE IF EXISTS {}").format(
                        sql.Identifier(partition_name)
                    )
                    await cur.execute(stmt)
                    dropped.append(partition_name)

        return dropped

    async def ensure_admin_audit_partitions(
        self,
        months_ahead: int = 2,
        now: datetime | None = None,
    ) -> list[str]:
        """Create current and upcoming monthly admin-audit partitions."""
        if months_ahead < 0:
            raise ValueError("months_ahead must be >= 0")
        base = _normalize_utc(now or datetime.now(UTC))
        ensured: list[str] = []
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            for offset in range(months_ahead + 1):
                total_months = base.year * 12 + base.month - 1 + offset
                year, month_zero = divmod(total_months, 12)
                start, end, suffix = monthly_partition_bounds(
                    datetime(year, month_zero + 1, 1, tzinfo=UTC)
                )
                name = f"admin_audit_events_{suffix}"
                if _ADMIN_PARTITION_NAME_RE.fullmatch(name) is None:
                    raise ValueError(f"Invalid admin audit partition name: {name!r}")
                stmt = sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {} PARTITION OF admin_audit_events "
                    "FOR VALUES FROM ({}) TO ({})"
                ).format(
                    sql.Identifier(name),
                    sql.Literal(start.strftime("%Y-%m-%dT%H:%M:%SZ")),
                    sql.Literal(end.strftime("%Y-%m-%dT%H:%M:%SZ")),
                )
                await cur.execute(stmt)
                ensured.append(name)
        return ensured

    async def drop_expired_admin_audit_partitions(
        self,
        retention_days: int = 365,
        now: datetime | None = None,
    ) -> list[str]:
        """Drop monthly admin-audit partitions outside the configured retention window."""
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1")
        cutoff = _normalize_utc(now or datetime.now(UTC)) - timedelta(days=retention_days)
        dropped: list[str] = []
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT c.relname FROM pg_inherits i
                JOIN pg_class c ON c.oid = i.inhrelid
                JOIN pg_class p ON p.oid = i.inhparent
                WHERE p.relname = 'admin_audit_events'
                ORDER BY c.relname ASC
                """
            )
            for (relname,) in await cur.fetchall():
                name = str(relname)
                match = _ADMIN_PARTITION_NAME_RE.fullmatch(name)
                if match is None:
                    continue
                year, month = int(match.group(1)), int(match.group(2))
                if not 1 <= month <= 12:
                    continue
                _, month_end, _ = monthly_partition_bounds(
                    datetime(year, month, 1, tzinfo=UTC)
                )
                if month_end <= cutoff:
                    await cur.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(name))
                    )
                    dropped.append(name)
        return dropped
