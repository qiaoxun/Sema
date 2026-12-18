from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.auth.passwords import hash_password
from semantic_layer.config import Settings
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.user_validation import (
    normalize_org_scopes,
    normalize_tenant_id,
    normalize_username,
    validate_password,
)

_SELECT_COLUMNS = (
    "id, username, password_hash, tenant_id, roles, org_scopes, is_active, "
    "created_at, updated_at, must_change_password, auth_version, version, last_login_at"
)


class DuplicateUsernameError(ValueError):
    """Raised when attempting to create a user whose username already exists."""


class UserPublic(BaseModel):
    """Public user projection with password hashes omitted."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    username: str
    tenant_id: str
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()
    is_active: bool = True
    must_change_password: bool = False
    version: int = 1
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class UserRecord(BaseModel):
    """Internal user account record holding a salted scrypt password hash."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    username: str
    password_hash: str = Field(exclude=True, repr=False)
    tenant_id: str
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()
    is_active: bool = True
    must_change_password: bool = False
    auth_version: int = 0
    version: int = 1
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    def to_public(self) -> UserPublic:
        """Return a safe public view of the user without credential hashes."""
        return UserPublic(
            id=self.id,
            username=self.username,
            tenant_id=self.tenant_id,
            roles=self.roles,
            org_scopes=self.org_scopes,
            is_active=self.is_active,
            must_change_password=self.must_change_password,
            version=self.version,
            last_login_at=self.last_login_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


def _decode_string_tuple(raw_value: Any) -> tuple[str, ...]:
    if isinstance(raw_value, str):
        parsed = json.loads(raw_value)
    else:
        parsed = raw_value or []
    return tuple(str(item).strip() for item in parsed if str(item).strip())


def _normalize_items(items: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for raw in items:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


def _row_to_record(row: tuple[Any, ...]) -> UserRecord:
    user_id, username, password_hash, tenant_id, roles, scopes, active, created, updated = row[:9]
    lifecycle = row[9:] + (False, 0, 1, None)[len(row[9:]):]
    must_change, auth_version, version, last_login = lifecycle
    raw_id = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
    return UserRecord(
        id=raw_id,
        username=str(username),
        password_hash=str(password_hash),
        tenant_id=str(tenant_id),
        roles=_decode_string_tuple(roles),
        org_scopes=_decode_string_tuple(scopes),
        is_active=bool(active),
        created_at=created,
        updated_at=updated,
        must_change_password=bool(must_change),
        auth_version=int(auth_version),
        version=int(version),
        last_login_at=last_login,
    )


class PostgresUserStore:
    """PostgreSQL store for local username/password authentication accounts."""

    def __init__(self, meta_db: MetadataDB) -> None:
        self._db = meta_db

    async def create_user(
        self,
        *,
        username: str,
        password: str,
        tenant_id: str,
        roles: Sequence[str] = (),
        org_scopes: Sequence[str] = (),
        is_active: bool = True,
        must_change_password: bool = True,
        if_not_exists: bool = False,
    ) -> UserRecord | None:
        """Create a local user with a salted scrypt hash."""
        clean_username = normalize_username(username)
        clean_tenant = normalize_tenant_id(tenant_id)
        clean_password = validate_password(password, username=clean_username)

        user_id = uuid.uuid4()
        password_hash = hash_password(clean_password)
        roles_json = json.dumps(_normalize_items(roles), separators=(",", ":"))
        scopes_json = json.dumps(normalize_org_scopes(org_scopes), separators=(",", ":"))

        conflict_clause = "ON CONFLICT (username) DO NOTHING " if if_not_exists else ""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    f"""
                    INSERT INTO users (
                        id, username, password_hash, tenant_id, roles, org_scopes,
                        is_active, must_change_password
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                    {conflict_clause}RETURNING {_SELECT_COLUMNS}
                    """,
                    (
                        user_id,
                        clean_username,
                        password_hash,
                        clean_tenant,
                        roles_json,
                        scopes_json,
                        is_active,
                        must_change_password,
                    ),
                )
            except Exception as exc:
                if type(exc).__name__ == "UniqueViolation":
                    raise DuplicateUsernameError(
                        f"User '{clean_username}' already exists"
                    ) from exc
                raise
            row = await cur.fetchone()
        if row is None:
            return None
        return _row_to_record(row)

    async def get_by_username(self, username: str) -> UserRecord | None:
        """Fetch an account by unique, case-insensitive username."""
        try:
            clean_username = normalize_username(username)
        except ValueError:
            return None
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM users WHERE username = %s",
                (clean_username,),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def get_by_id(self, user_id: UUID) -> UserRecord | None:
        """Fetch an account by its stable identifier."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s",
                (user_id,),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def set_password(self, username: str, new_password: str) -> UserRecord | None:
        """Reset a password, require a change at next login, and revoke sessions."""
        clean_username = normalize_username(username)
        password_hash = hash_password(validate_password(new_password, username=clean_username))
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE users
                SET password_hash = %s, must_change_password = true,
                    auth_version = auth_version + 1, version = version + 1, updated_at = now()
                WHERE username = %s
                RETURNING {_SELECT_COLUMNS}
                """,
                (password_hash, clean_username),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def change_password(
        self,
        user_id: UUID,
        new_password: str,
        *,
        expected_version: int,
    ) -> UserRecord | None:
        """Change a self-service password only if no concurrent admin mutation occurred."""
        user = await self.get_by_id(user_id)
        if user is None or user.version != expected_version:
            return None
        password_hash = hash_password(validate_password(new_password, username=user.username))
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""UPDATE users
                SET password_hash = %s, must_change_password = false,
                    auth_version = auth_version + 1, version = version + 1, updated_at = now()
                WHERE id = %s AND version = %s
                RETURNING {_SELECT_COLUMNS}
                """,
                (password_hash, user_id, expected_version),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def set_active(self, username: str, *, is_active: bool) -> UserRecord | None:
        """Enable or disable a local user account and revoke prior sessions."""
        clean_username = normalize_username(username)
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE users
                SET is_active = %s, auth_version = auth_version + 1,
                    version = version + 1, updated_at = now()
                WHERE username = %s AND is_active IS DISTINCT FROM %s
                RETURNING {_SELECT_COLUMNS}
                """,
                (is_active, clean_username, is_active),
            )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else await self.get_by_username(clean_username)

    async def record_login(
        self,
        user_id: UUID,
        *,
        expected_version: int,
        expected_auth_version: int,
    ) -> bool:
        """Record login only if no account mutation raced password verification."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """UPDATE users SET last_login_at = now()
                WHERE id = %s AND version = %s AND auth_version = %s AND is_active = true
                RETURNING id""",
                (user_id, expected_version, expected_auth_version),
            )
            return await cur.fetchone() is not None

    async def list_users(self, tenant_id: str | None = None) -> list[UserPublic]:
        """List local accounts without exposing password hashes."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            if tenant_id is None:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users ORDER BY username ASC"
                )
            else:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE tenant_id = %s ORDER BY username ASC",
                    (tenant_id,),
                )
            rows = await cur.fetchall()
        return [_row_to_record(row).to_public() for row in rows]


async def ensure_bootstrap_admin(
    user_store: PostgresUserStore,
    settings: Settings,
) -> UserRecord | None:
    """Idempotently seed the bootstrap admin account when configured in settings."""
    if not settings.bootstrap_admin_username or not settings.bootstrap_admin_password:
        return None
    return await user_store.create_user(
        username=settings.bootstrap_admin_username,
        password=settings.bootstrap_admin_password.get_secret_value(),
        tenant_id=settings.bootstrap_admin_tenant_id,
        roles=settings.bootstrap_admin_roles,
        org_scopes=(),
        is_active=True,
        if_not_exists=True,
    )
