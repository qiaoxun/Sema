from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from semantic_layer.storage.admin_audit import (
    AdminAuditStore,
    ensure_current_admin_audit_partition,
)
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.user_validation import (
    normalize_org_scopes,
    normalize_tenant_id,
)

McpTokenStatus = Literal["active", "revoked", "expired"]
McpTokenExpiryPreset = Literal["7d", "30d", "90d", "1y", "never"]

MCP_TOKEN_EXPIRY_TTL_SEC: dict[McpTokenExpiryPreset, int] = {
    "7d": 7 * 86_400,
    "30d": 30 * 86_400,
    "90d": 90 * 86_400,
    "1y": 365 * 86_400,
    # Keep a numeric `exp` claim so verify_jwt_token's required `exp` check stays enforced.
    "never": 10 * 365 * 86_400,
}

MCP_TOKEN_CREATE_ACTION = "mcp_token_create"
MCP_TOKEN_REVOKE_ACTION = "mcp_token_revoke"

_LAST_USED_THROTTLE_SEC = 60.0
_SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$")

_SELECT_COLUMNS = (
    "id, name, tenant_id, subject, roles, org_scopes, token_prefix, "
    "expires_at, created_by, created_at, revoked_at, revoked_by, last_used_at"
)


class McpTokenNotFoundError(LookupError):
    """Raised when the requested MCP token record does not exist."""


class McpTokenAlreadyRevokedError(ValueError):
    """Raised when attempting to revoke an already-revoked MCP token."""


class McpTokenForbiddenError(PermissionError):
    """Raised when a tenant admin attempts to act on another tenant's MCP token."""


class McpTokenPublic(BaseModel):
    """Safe public representation of a persisted MCP token (raw JWT is never stored)."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    name: str
    tenant_id: str
    subject: str
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()
    token_prefix: str
    expires_at: datetime | None = None
    created_by: str
    created_at: datetime
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    last_used_at: datetime | None = None
    status: McpTokenStatus


class McpTokenPage(BaseModel):
    """Paginated list of MCP token metadata records."""

    model_config = ConfigDict(frozen=True)

    items: list[McpTokenPublic]
    total: int
    limit: int
    offset: int


def normalize_token_name(value: str) -> str:
    """Validate and normalize a human-readable MCP token label."""
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= 100:
        raise ValueError("token name must be between 1 and 100 characters")
    return cleaned


def normalize_subject(value: str) -> str:
    """Validate and normalize the JWT subject (`sub`) for an MCP service agent."""
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= 128 or not _SUBJECT_RE.fullmatch(cleaned):
        raise ValueError(
            "subject must be 1-128 characters starting with alphanumeric and using '.', '_', ':', '@', '/' or '-'"
        )
    return cleaned


def normalize_roles(values: Sequence[str]) -> tuple[str, ...]:
    """Deduplicate and strip non-empty role names preserving order."""
    seen: list[str] = []
    for raw in values:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen)


def build_token_hint(raw_jwt: str) -> str:
    """Return a non-sensitive trailing hint to help admins distinguish tokens."""
    if len(raw_jwt) <= 12:
        return "..."
    return f"...{raw_jwt[-8:]}"


def compute_token_status(
    *,
    revoked_at: datetime | None,
    expires_at: datetime | None,
    now: datetime | None = None,
) -> McpTokenStatus:
    """Derive current token lifecycle status from revocation and expiry timestamps."""
    if revoked_at is not None:
        return "revoked"
    if expires_at is not None:
        current = now if now is not None else datetime.now(UTC)
        exp_utc = expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at.astimezone(UTC)
        if exp_utc <= current:
            return "expired"
    return "active"


def _decode_string_tuple(raw_value: Any) -> tuple[str, ...]:
    if isinstance(raw_value, str):
        parsed = json.loads(raw_value)
    else:
        parsed = raw_value or []
    return tuple(str(item).strip() for item in parsed if str(item).strip())


def _row_to_public(row: tuple[Any, ...], *, now: datetime | None = None) -> McpTokenPublic:
    (
        token_id,
        name,
        tenant_id,
        subject,
        roles,
        org_scopes,
        token_prefix,
        expires_at,
        created_by,
        created_at,
        revoked_at,
        revoked_by,
        last_used_at,
    ) = row
    parsed_id = token_id if isinstance(token_id, UUID) else UUID(str(token_id))
    return McpTokenPublic(
        id=parsed_id,
        name=str(name),
        tenant_id=str(tenant_id),
        subject=str(subject),
        roles=_decode_string_tuple(roles),
        org_scopes=_decode_string_tuple(org_scopes),
        token_prefix=str(token_prefix),
        expires_at=expires_at,
        created_by=str(created_by),
        created_at=created_at,
        revoked_at=revoked_at,
        revoked_by=str(revoked_by) if revoked_by is not None else None,
        last_used_at=last_used_at,
        status=compute_token_status(revoked_at=revoked_at, expires_at=expires_at, now=now),
    )


def _audit_snapshot(record: McpTokenPublic) -> dict[str, Any]:
    return {
        "id": str(record.id),
        "name": record.name,
        "tenant_id": record.tenant_id,
        "subject": record.subject,
        "roles": list(record.roles),
        "org_scopes": list(record.org_scopes),
        "token_prefix": record.token_prefix,
        "expires_at": record.expires_at.isoformat() if record.expires_at is not None else None,
        "status": record.status,
    }


class McpTokenStore:
    """PostgreSQL store for revocable, agent-scoped MCP JWT token metadata."""

    def __init__(self, meta_db: MetadataDB) -> None:
        self._db = meta_db
        self._last_touched: dict[UUID, float] = {}

    async def get_by_id(self, token_id: UUID) -> McpTokenPublic | None:
        """Fetch a single MCP token metadata record by its UUID/jti."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM mcp_tokens WHERE id = %s",
                (token_id,),
            )
            row = await cur.fetchone()
        return _row_to_public(row) if row is not None else None

    async def touch_last_used(self, token_id: UUID) -> None:
        """Best-effort throttled update of `last_used_at` for an active MCP token."""
        now_mono = time.monotonic()
        last_mono = self._last_touched.get(token_id)
        if last_mono is not None and (now_mono - last_mono) < _LAST_USED_THROTTLE_SEC:
            return
        self._last_touched[token_id] = now_mono
        if len(self._last_touched) > 10_000:
            cutoff = now_mono - _LAST_USED_THROTTLE_SEC
            self._last_touched = {
                key: ts for key, ts in self._last_touched.items() if ts >= cutoff
            }
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE mcp_tokens SET last_used_at = now() WHERE id = %s AND revoked_at IS NULL",
                (token_id,),
            )

    async def create(
        self,
        *,
        token_id: UUID,
        name: str,
        tenant_id: str,
        subject: str,
        roles: Sequence[str],
        org_scopes: Sequence[str],
        token_prefix: str,
        expires_at: datetime | None,
        actor_tenant_id: str,
        actor_user_id: str,
        trace_id: str,
    ) -> McpTokenPublic:
        """Persist a newly minted MCP token's metadata and write an immutable audit event."""
        clean_name = normalize_token_name(name)
        clean_tenant = normalize_tenant_id(tenant_id)
        clean_subject = normalize_subject(subject)
        clean_roles = normalize_roles(roles)
        clean_scopes = normalize_org_scopes(org_scopes)

        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    INSERT INTO mcp_tokens (
                        id, name, tenant_id, subject, roles, org_scopes,
                        token_prefix, expires_at, created_by
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)
                    RETURNING {_SELECT_COLUMNS}
                    """,
                    (
                        token_id,
                        clean_name,
                        clean_tenant,
                        clean_subject,
                        json.dumps(list(clean_roles), separators=(",", ":")),
                        json.dumps(list(clean_scopes), separators=(",", ":")),
                        token_prefix,
                        expires_at,
                        actor_user_id,
                    ),
                )
                row = await cur.fetchone()
                record = _row_to_public(row)
                await AdminAuditStore.record_in_transaction(
                    cur,
                    tenant_id=clean_tenant,
                    actor_tenant_id=actor_tenant_id,
                    actor_user_id=actor_user_id,
                    target_user_id=None,
                    target_username=f"mcp_token:{clean_name}",
                    action=MCP_TOKEN_CREATE_ACTION,
                    before_state=None,
                    after_state=_audit_snapshot(record),
                    reason=None,
                    trace_id=trace_id,
                )
        return record

    async def revoke(
        self,
        *,
        token_id: UUID,
        actor_tenant_id: str,
        actor_user_id: str,
        platform_admin: bool,
        trace_id: str,
    ) -> McpTokenPublic:
        """Soft-revoke an MCP token and record the revocation in admin_audit_events."""
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM mcp_tokens WHERE id = %s FOR UPDATE",
                    (token_id,),
                )
                existing_row = await cur.fetchone()
                if existing_row is None:
                    raise McpTokenNotFoundError("MCP token not found")
                before = _row_to_public(existing_row)
                if not platform_admin and before.tenant_id != actor_tenant_id:
                    raise McpTokenForbiddenError("Resource belongs to another tenant")
                if before.revoked_at is not None:
                    raise McpTokenAlreadyRevokedError("MCP token is already revoked")

                await cur.execute(
                    f"""
                    UPDATE mcp_tokens
                    SET revoked_at = now(), revoked_by = %s
                    WHERE id = %s
                    RETURNING {_SELECT_COLUMNS}
                    """,
                    (actor_user_id, token_id),
                )
                updated_row = await cur.fetchone()
                after = _row_to_public(updated_row)
                await AdminAuditStore.record_in_transaction(
                    cur,
                    tenant_id=after.tenant_id,
                    actor_tenant_id=actor_tenant_id,
                    actor_user_id=actor_user_id,
                    target_user_id=None,
                    target_username=f"mcp_token:{after.name}",
                    action=MCP_TOKEN_REVOKE_ACTION,
                    before_state=_audit_snapshot(before),
                    after_state=_audit_snapshot(after),
                    reason=None,
                    trace_id=trace_id,
                )
        self._last_touched.pop(token_id, None)
        return after

    async def list_tokens(
        self,
        *,
        caller_tenant_id: str,
        platform_admin: bool,
        tenant_id: str | None = None,
        status: Literal["all", "active", "revoked", "expired"] = "all",
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> McpTokenPage:
        """List MCP token metadata with tenant isolation, status filtering, and pagination."""
        clauses: list[str] = []
        params: list[Any] = []

        if platform_admin:
            if tenant_id and tenant_id.strip():
                clauses.append("tenant_id = %s")
                params.append(normalize_tenant_id(tenant_id))
        else:
            if tenant_id and tenant_id.strip() and normalize_tenant_id(tenant_id) != caller_tenant_id:
                raise McpTokenForbiddenError("Resource belongs to another tenant")
            clauses.append("tenant_id = %s")
            params.append(caller_tenant_id)

        if status == "revoked":
            clauses.append("revoked_at IS NOT NULL")
        elif status == "expired":
            clauses.append("revoked_at IS NULL AND expires_at IS NOT NULL AND expires_at <= now()")
        elif status == "active":
            clauses.append("revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())")

        if search and search.strip():
            pattern = f"%{search.strip()}%"
            clauses.append("(name ILIKE %s OR subject ILIKE %s OR created_by ILIKE %s)")
            params.extend([pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(int(limit), 200))
        safe_offset = max(0, int(offset))

        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f"SELECT COUNT(*) FROM mcp_tokens {where_sql}", params)
            total = int((await cur.fetchone())[0])
            await cur.execute(
                f"""
                SELECT {_SELECT_COLUMNS}
                FROM mcp_tokens
                {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                [*params, safe_limit, safe_offset],
            )
            rows = await cur.fetchall()

        now = datetime.now(UTC)
        return McpTokenPage(
            items=[_row_to_public(row, now=now) for row in rows],
            total=total,
            limit=safe_limit,
            offset=safe_offset,
        )


__all__ = [
    "MCP_TOKEN_CREATE_ACTION",
    "MCP_TOKEN_EXPIRY_TTL_SEC",
    "MCP_TOKEN_REVOKE_ACTION",
    "McpTokenAlreadyRevokedError",
    "McpTokenExpiryPreset",
    "McpTokenForbiddenError",
    "McpTokenNotFoundError",
    "McpTokenPage",
    "McpTokenPublic",
    "McpTokenStatus",
    "McpTokenStore",
    "build_token_hint",
    "compute_token_status",
    "normalize_roles",
    "normalize_subject",
    "normalize_token_name",
]
