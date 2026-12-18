from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from semantic_layer.auth.context import CallerContext
from semantic_layer.auth.passwords import hash_password
from semantic_layer.storage.admin_audit import (
    AdminAuditStore,
    ensure_current_admin_audit_partition,
)
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.user_validation import (
    normalize_org_scopes,
    normalize_tenant_id,
    normalize_username,
    validate_password,
)
from semantic_layer.storage.users import (
    _SELECT_COLUMNS,
    DuplicateUsernameError,
    UserPublic,
    UserRecord,
    _row_to_record,
)

_ROLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


def _required_reason(value: str) -> str:
    reason = value.strip()
    if not 10 <= len(reason) <= 500:
        raise ValueError("reason must be between 10 and 500 characters")
    return reason


class UserNotFoundError(LookupError):
    pass


class UserVersionConflictError(RuntimeError):
    pass


class LastAdminError(RuntimeError):
    pass


class UserManagementStore:
    """Transactional local-account mutations with same-transaction audit writes."""

    def __init__(self, meta_db: MetadataDB) -> None:
        self._db = meta_db

    @staticmethod
    def _roles(values: Sequence[str]) -> tuple[str, ...]:
        roles: list[str] = []
        for raw in values:
            role = raw.strip()
            if not _ROLE_RE.fullmatch(role):
                raise ValueError("roles must be valid 1-64 character identifiers")
            if role not in roles:
                roles.append(role)
        return tuple(roles)

    @staticmethod
    def _state(user: UserRecord) -> dict[str, Any]:
        return {
            "tenant_id": user.tenant_id,
            "roles": list(user.roles),
            "org_scopes": list(user.org_scopes),
            "is_active": user.is_active,
            "must_change_password": user.must_change_password,
            "auth_version": user.auth_version,
            "version": user.version,
        }

    async def list_users(
        self,
        *,
        tenant_id: str | None,
        query: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        exclude_roles: Sequence[str] = (),
        sort: str = "username",
        direction: str = "asc",
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[UserPublic], int]:
        columns = {"username": "username", "created_at": "created_at", "updated_at": "updated_at"}
        if sort not in columns or direction not in {"asc", "desc"}:
            raise ValueError("invalid user sort")
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = %s")
            params.append(tenant_id)
        if query:
            clauses.append("username ILIKE %s")
            params.append(f"%{query.strip()}%")
        if role:
            clauses.append("roles @> %s::jsonb")
            params.append(json.dumps([role]))
        if is_active is not None:
            clauses.append("is_active = %s")
            params.append(is_active)
        if exclude_roles:
            clauses.append("NOT (roles ?| %s::text[])")
            params.append(list(exclude_roles))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(f"SELECT COUNT(*) FROM users {where}", tuple(params))
            total = int((await cur.fetchone())[0])
            await cur.execute(
                f"SELECT {_SELECT_COLUMNS} FROM users {where} "
                f"ORDER BY {columns[sort]} {direction.upper()} LIMIT %s OFFSET %s",
                (*params, limit, offset),
            )
            rows = await cur.fetchall()
        return [_row_to_record(row).to_public() for row in rows], total

    async def get_user(self, user_id: UUID, *, tenant_id: str | None = None) -> UserRecord | None:
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            if tenant_id is None:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s", (user_id,)
                )
            else:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s AND tenant_id = %s",
                    (user_id, tenant_id),
                )
            row = await cur.fetchone()
        return _row_to_record(row) if row is not None else None

    async def list_tenants(self) -> list[str]:
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT tenant_id FROM users UNION SELECT tenant_id FROM domains "
                "UNION SELECT tenant_id FROM datasources WHERE tenant_id IS NOT NULL "
                "ORDER BY tenant_id"
            )
            return [str(row[0]) for row in await cur.fetchall()]

    async def list_protected_roles(self) -> set[str]:
        """Return every currently published RLS bypass role from model IR."""
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """SELECT DISTINCT bypass.value AS role
                FROM domains d
                JOIN model_versions mv ON mv.id = d.published_version_id
                CROSS JOIN LATERAL jsonb_each(mv.compiled_ir->'entities') entity
                CROSS JOIN LATERAL jsonb_array_elements(
                    COALESCE(entity.value->'rls_policies', '[]'::jsonb)
                ) policy
                CROSS JOIN LATERAL jsonb_array_elements_text(
                    COALESCE(policy.value->'bypass_roles', '[]'::jsonb)
                ) bypass(value)
                WHERE mv.status = 'published'"""
            )
            return {str(row[0]) for row in await cur.fetchall() if row[0]}

    async def create_user(
        self,
        *,
        username: str,
        password: str,
        tenant_id: str,
        roles: Sequence[str],
        org_scopes: Sequence[str],
        actor: CallerContext,
        reason: str | None = None,
    ) -> UserRecord:
        clean_username = normalize_username(username)
        clean_tenant = normalize_tenant_id(tenant_id)
        clean_password = validate_password(password, username=clean_username)
        clean_roles = self._roles(roles)
        clean_scopes = normalize_org_scopes(org_scopes)
        user_id = uuid.uuid4()
        password_hash = hash_password(clean_password)
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
                try:
                    await cur.execute(
                        f"""INSERT INTO users (
                            id, username, password_hash, tenant_id, roles, org_scopes,
                            is_active, must_change_password
                        ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, true, true)
                        RETURNING {_SELECT_COLUMNS}""",
                        (user_id, clean_username, password_hash, clean_tenant,
                         json.dumps(clean_roles), json.dumps(clean_scopes)),
                    )
                except Exception as exc:
                    if type(exc).__name__ == "UniqueViolation":
                        raise DuplicateUsernameError(clean_username) from exc
                    raise
                row = await cur.fetchone()
                assert row is not None
                user = _row_to_record(row)
                await AdminAuditStore.record_in_transaction(
                    cur, tenant_id=clean_tenant, actor_tenant_id=actor.tenant_id,
                    actor_user_id=actor.user_id, target_user_id=user.id,
                    target_username=user.username, action="user.create", before_state=None,
                    after_state=self._state(user), reason=reason, trace_id=actor.trace_id,
                )
        return user

    async def update_user(
        self,
        user_id: UUID,
        *,
        expected_version: int,
        actor: CallerContext,
        admin_roles: Sequence[str],
        platform_roles: Sequence[str],
        changes: dict[str, Any],
        reason: str | None,
    ) -> UserRecord:
        if not changes:
            user = await self.get_user(user_id)
            if user is None:
                raise UserNotFoundError(str(user_id))
            return user
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s FOR UPDATE", (user_id,)
                )
                row = await cur.fetchone()
                if row is None:
                    raise UserNotFoundError(str(user_id))
                current = _row_to_record(row)
                if current.version != expected_version:
                    raise UserVersionConflictError(str(user_id))
                tenant = (
                    normalize_tenant_id(changes["tenant_id"])
                    if "tenant_id" in changes
                    else current.tenant_id
                )
                if tenant != current.tenant_id and current.last_login_at is not None:
                    raise UserVersionConflictError("Account has already been used")
                roles = self._roles(changes.get("roles", current.roles))
                scopes = normalize_org_scopes(changes.get("org_scopes", current.org_scopes))
                active = bool(changes.get("is_active", current.is_active))
                await self._protect_last_admin(
                    cur, current, roles, tenant, active, admin_roles, platform_roles
                )
                self._require_reason(
                    current, roles, tenant, active, reason, admin_roles, platform_roles
                )
                await cur.execute(
                    f"""UPDATE users SET tenant_id = %s, roles = %s::jsonb,
                        org_scopes = %s::jsonb, is_active = %s,
                        auth_version = auth_version + 1, version = version + 1,
                        updated_at = now() WHERE id = %s AND version = %s
                        RETURNING {_SELECT_COLUMNS}""",
                    (tenant, json.dumps(roles), json.dumps(scopes), active,
                     user_id, expected_version),
                )
                updated_row = await cur.fetchone()
                if updated_row is None:
                    raise UserVersionConflictError(str(user_id))
                updated = _row_to_record(updated_row)
                action = "user.update"
                if current.is_active and not active:
                    action = "user.disable"
                elif not current.is_active and active:
                    action = "user.enable"
                await AdminAuditStore.record_in_transaction(
                    cur, tenant_id=current.tenant_id, actor_tenant_id=actor.tenant_id,
                    actor_user_id=actor.user_id, target_user_id=current.id,
                    target_username=current.username, action=action,
                    before_state=self._state(current), after_state=self._state(updated),
                    reason=reason, trace_id=actor.trace_id,
                )
        return updated

    async def change_password(
        self,
        user_id: UUID,
        *,
        password: str,
        expected_version: int,
        actor: CallerContext,
    ) -> UserRecord:
        """Change a local password atomically with revocation and audit recording."""
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s FOR UPDATE",
                    (user_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    raise UserNotFoundError(str(user_id))
                current = _row_to_record(row)
                if current.version != expected_version:
                    raise UserVersionConflictError(str(user_id))
                clean_password = validate_password(password, username=current.username)
                updated = await self._update_password(
                    cur, current, hash_password(clean_password), must_change=False
                )
                await AdminAuditStore.record_in_transaction(
                    cur, tenant_id=current.tenant_id, actor_tenant_id=actor.tenant_id,
                    actor_user_id=actor.user_id, target_user_id=current.id,
                    target_username=current.username, action="user.password_change",
                    before_state=self._state(current), after_state=self._state(updated),
                    reason=None, trace_id=actor.trace_id,
                )
        return updated

    async def reset_password(
        self,
        user_id: UUID,
        *,
        password: str,
        expected_version: int,
        actor: CallerContext,
        reason: str,
    ) -> UserRecord:
        reason = _required_reason(reason)
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s FOR UPDATE", (user_id,)
                )
                row = await cur.fetchone()
                if row is None:
                    raise UserNotFoundError(str(user_id))
                current = _row_to_record(row)
                if current.version != expected_version:
                    raise UserVersionConflictError(str(user_id))
                clean_password = validate_password(password, username=current.username)
                updated = await self._update_password(
                    cur, current, hash_password(clean_password), must_change=True
                )
                await AdminAuditStore.record_in_transaction(
                    cur, tenant_id=current.tenant_id, actor_tenant_id=actor.tenant_id,
                    actor_user_id=actor.user_id, target_user_id=current.id,
                    target_username=current.username, action="user.password_reset",
                    before_state=self._state(current), after_state=self._state(updated),
                    reason=reason, trace_id=actor.trace_id,
                )
        return updated

    async def revoke_sessions(
        self,
        user_id: UUID,
        *,
        expected_version: int,
        actor: CallerContext,
        reason: str,
    ) -> UserRecord:
        reason = _required_reason(reason)
        await ensure_current_admin_audit_partition(self._db)
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM users WHERE id = %s FOR UPDATE", (user_id,)
                )
                row = await cur.fetchone()
                if row is None:
                    raise UserNotFoundError(str(user_id))
                current = _row_to_record(row)
                if current.version != expected_version:
                    raise UserVersionConflictError(str(user_id))
                await cur.execute(
                    f"UPDATE users SET auth_version = auth_version + 1, version = version + 1, "
                    f"updated_at = now() WHERE id = %s RETURNING {_SELECT_COLUMNS}", (user_id,)
                )
                changed = await cur.fetchone()
                assert changed is not None
                updated = _row_to_record(changed)
                await AdminAuditStore.record_in_transaction(
                    cur, tenant_id=current.tenant_id, actor_tenant_id=actor.tenant_id,
                    actor_user_id=actor.user_id, target_user_id=current.id,
                    target_username=current.username, action="user.sessions_revoked",
                    before_state=self._state(current), after_state=self._state(updated),
                    reason=reason, trace_id=actor.trace_id,
                )
        return updated

    async def _update_password(
        self, cur: Any, current: UserRecord, password_hash: str, *, must_change: bool
    ) -> UserRecord:
        await cur.execute(
            f"""UPDATE users SET password_hash = %s, must_change_password = %s,
                auth_version = auth_version + 1, version = version + 1,
                updated_at = now() WHERE id = %s RETURNING {_SELECT_COLUMNS}""",
            (password_hash, must_change, current.id),
        )
        row = await cur.fetchone()
        assert row is not None
        return _row_to_record(row)

    async def _protect_last_admin(
        self, cur: Any, current: UserRecord, roles: tuple[str, ...], tenant: str,
        active: bool, admin_roles: Sequence[str], platform_roles: Sequence[str],
    ) -> None:
        next_admin = active and tenant == current.tenant_id and bool(set(roles) & set(admin_roles))
        next_platform = active and bool(set(roles) & set(platform_roles))
        old_admin = current.is_active and bool(set(current.roles) & set(admin_roles))
        old_platform = current.is_active and bool(set(current.roles) & set(platform_roles))
        if not ((old_admin and not next_admin) or (old_platform and not next_platform)):
            return
        await cur.execute("SELECT id, tenant_id, roles, is_active FROM users")
        rows = await cur.fetchall()
        tenant_count = sum(
            1 for user_id, tenant_id, raw_roles, is_active in rows
            if user_id != current.id and str(tenant_id) == current.tenant_id and is_active
            and bool(set(_decode_roles(raw_roles)) & set(admin_roles))
        )
        if old_admin and not next_admin and tenant_count == 0:
            raise LastAdminError("cannot remove the last active tenant administrator")
        platform_count = sum(
            1 for user_id, _tenant, raw_roles, is_active in rows
            if user_id != current.id and is_active
            and bool(set(_decode_roles(raw_roles)) & set(platform_roles))
        )
        if old_platform and not next_platform and platform_count <= 1:
            raise LastAdminError("cannot remove the last active platform administrator")

    @staticmethod
    def _require_reason(
        current: UserRecord, roles: tuple[str, ...], tenant: str, active: bool,
        reason: str | None, admin_roles: Sequence[str], platform_roles: Sequence[str],
    ) -> None:
        protected = set(platform_roles) | set(admin_roles)
        protected_changed = bool((set(current.roles) ^ set(roles)) & protected)
        required = (current.is_active and not active) or (tenant != current.tenant_id) or protected_changed
        if required and (reason is None or not 10 <= len(reason.strip()) <= 500):
            raise ValueError("a 10-500 character reason is required for this change")


def _decode_roles(raw_roles: Any) -> tuple[str, ...]:
    if isinstance(raw_roles, str):
        return tuple(json.loads(raw_roles))
    return tuple(raw_roles or ())
