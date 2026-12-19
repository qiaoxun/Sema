from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg import sql
from pydantic import BaseModel, ConfigDict

from semantic_layer.storage.db import MetadataDB

_ENSURED_ADMIN_AUDIT_PARTITIONS: set[tuple[str, str]] = set()


async def ensure_current_admin_audit_partition(meta_db: MetadataDB) -> None:
    """Create the current month partition before starting an audited transaction."""
    dsn = getattr(meta_db, "dsn", None)
    db_key = hashlib.sha256(dsn.encode("utf-8")).hexdigest() if isinstance(dsn, str) else str(id(meta_db))
    local_month = datetime.now(UTC).strftime("%Y_%m")
    if (db_key, local_month) in _ENSURED_ADMIN_AUDIT_PARTITIONS:
        return

    async with meta_db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("admin_audit_events",),
            )
            await cur.execute("SELECT date_trunc('month', clock_timestamp())")
            db_month = (await cur.fetchone())[0].astimezone(UTC)
            starts = [db_month.replace(day=1, hour=0, minute=0, second=0, microsecond=0)]
            if starts[0].month == 12:
                starts.append(starts[0].replace(year=starts[0].year + 1, month=1))
            else:
                starts.append(starts[0].replace(month=starts[0].month + 1))
            ensured_suffixes: list[str] = []
            for start in starts:
                if start.month == 12:
                    end = start.replace(year=start.year + 1, month=1)
                else:
                    end = start.replace(month=start.month + 1)
                suffix = f"{start.year:04d}_{start.month:02d}"
                ensured_suffixes.append(suffix)
                partition_name = f"admin_audit_events_{suffix}"
                await cur.execute("SELECT to_regclass(%s)", (partition_name,))
                if (await cur.fetchone())[0] is None:
                    statement = sql.SQL(
                        "CREATE TABLE IF NOT EXISTS {} PARTITION OF admin_audit_events "
                        "FOR VALUES FROM ({}) TO ({})"
                    ).format(
                        sql.Identifier(partition_name),
                        sql.Literal(start.strftime("%Y-%m-%dT%H:%M:%SZ")),
                        sql.Literal(end.strftime("%Y-%m-%dT%H:%M:%SZ")),
                    )
                    await cur.execute(statement)
    for suffix in ensured_suffixes:
        _ENSURED_ADMIN_AUDIT_PARTITIONS.add((db_key, suffix))
    if local_month in ensured_suffixes:
        _ENSURED_ADMIN_AUDIT_PARTITIONS.add((db_key, local_month))


class AdminAuditEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: UUID
    tenant_id: str
    actor_tenant_id: str
    actor_user_id: str
    target_user_id: UUID | None
    target_username: str
    action: str
    before_state: dict[str, Any] | None = None
    after_state: dict[str, Any] | None = None
    reason: str | None = None
    trace_id: str
    outcome: str
    created_at: datetime


class AdminAuditPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[AdminAuditEvent]
    total: int
    limit: int
    offset: int


class AdminAuditStore:
    """Persist and query immutable, tenant-scoped user-administration events."""

    def __init__(self, meta_db: MetadataDB, *, retention_days: int = 365) -> None:
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1")
        self._db = meta_db
        self._retention_days = retention_days

    @staticmethod
    async def record_in_transaction(
        cursor: Any,
        *,
        tenant_id: str,
        actor_tenant_id: str,
        actor_user_id: str,
        target_user_id: UUID | None,
        target_username: str,
        action: str,
        before_state: dict[str, Any] | None,
        after_state: dict[str, Any] | None,
        reason: str | None,
        trace_id: str,
        outcome: str = "success",
    ) -> None:
        await cursor.execute(
            """
            INSERT INTO admin_audit_events (
                event_id, tenant_id, actor_tenant_id, actor_user_id, target_user_id,
                target_username, action, before_state, after_state, reason, trace_id, outcome
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)
            """,
            (
                uuid.uuid4(), tenant_id, actor_tenant_id, actor_user_id, target_user_id,
                target_username, action,
                json.dumps(before_state, separators=(",", ":")) if before_state is not None else None,
                json.dumps(after_state, separators=(",", ":")) if after_state is not None else None,
                reason, trace_id, outcome,
            ),
        )

    async def record_auth_event(
        self,
        *,
        tenant_id: str,
        actor_user_id: str,
        target_user_id: UUID | None,
        target_username: str,
        action: str,
        trace_id: str,
        success: bool,
    ) -> None:
        """Write a password-login or password-change security event."""
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await self.record_in_transaction(
                    cur,
                    tenant_id=tenant_id,
                    actor_tenant_id=tenant_id,
                    actor_user_id=actor_user_id,
                    target_user_id=target_user_id,
                    target_username=target_username,
                    action=action,
                    before_state=None,
                    after_state=None,
                    reason=None,
                    trace_id=trace_id,
                    outcome="success" if success else "failure",
                )

    def update_retention_days(self, retention_days: int) -> None:
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1")
        self._retention_days = retention_days

    async def query(
        self,
        *,
        caller_tenant_id: str,
        platform_admin: bool,
        target_user_id: UUID | None = None,
        target_username: str | None = None,
        action: str | None = None,
        tenant_id: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> AdminAuditPage:
        clauses: list[str] = []
        params: list[Any] = []
        if platform_admin:
            if tenant_id is not None:
                clauses.append("tenant_id = %s")
                params.append(tenant_id)
        else:
            clauses.append("tenant_id = %s")
            params.append(caller_tenant_id)
        clauses.append("created_at >= now() - (%s * interval '1 day')")
        params.append(self._retention_days)
        if target_user_id is not None:
            clauses.append("target_user_id = %s")
            params.append(target_user_id)
        if target_username is not None:
            clauses.append("target_username = %s")
            params.append(target_username)
        if action is not None:
            clauses.append("action = %s")
            params.append(action)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT COUNT(*) FROM admin_audit_events {where}", tuple(params)
            )
            total = int((await cur.fetchone())[0])
            await cur.execute(
                "SELECT event_id, tenant_id, actor_tenant_id, actor_user_id, target_user_id, "
                "target_username, action, before_state, after_state, reason, trace_id, outcome, created_at "
                f"FROM admin_audit_events {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (*params, limit, offset),
            )
            rows = await cur.fetchall()
        return AdminAuditPage(
            items=[
                AdminAuditEvent(
                    event_id=row[0], tenant_id=row[1], actor_tenant_id=row[2],
                    actor_user_id=row[3], target_user_id=row[4], target_username=row[5],
                    action=row[6], before_state=row[7], after_state=row[8], reason=row[9],
                    trace_id=row[10], outcome=row[11], created_at=row[12],
                )
                for row in rows
            ],
            total=total,
            limit=limit,
            offset=offset,
        )
