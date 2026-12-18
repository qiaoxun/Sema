from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Self

import pytest

from semantic_layer.auth.context import CallerContext
from semantic_layer.auth.passwords import hash_password
from semantic_layer.storage.user_management import (
    UserManagementStore,
    UserVersionConflictError,
)
from semantic_layer.storage.users import PostgresUserStore, UserRecord


class _Cursor:
    def __init__(self, db: _AccountDB) -> None:
        self.db = db
        self.row: tuple[Any, ...] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        if query.startswith("LOCK TABLE users"):
            return
        if query.startswith("UPDATE users SET last_login_at"):
            assert params is not None
            user_id, expected_version, expected_auth_version = params
            if self.db.bump_before_update:
                changed = list(self.db.row)
                changed[10] += 1
                changed[11] += 1
                self.db.row = tuple(changed)
            if (
                user_id != self.db.row[0]
                or expected_version != self.db.row[11]
                or expected_auth_version != self.db.row[10]
                or not self.db.row[6]
            ):
                self.row = None
                return
            changed = list(self.db.row)
            changed[8] = datetime.now(UTC)
            self.db.row = tuple(changed)
            self.row = (user_id,)
            return
        if "FROM users WHERE id = %s" in query:
            assert params is not None
            self.row = self.db.row if params[0] == self.db.row[0] else None
            return
        if "WHERE id = %s AND version = %s" in query:
            assert params is not None
            password_hash_value, user_id, expected_version = params
            if self.db.bump_before_update:
                values = list(self.db.row)
                values[10] += 1
                values[11] += 1
                self.db.row = tuple(values)
            current = self.db.row
            if user_id != current[0] or expected_version != current[11]:
                self.row = None
                return
            values = list(current)
            values[2] = password_hash_value
            values[8] = datetime.now(UTC)
            values[9] = False
            values[10] += 1
            values[11] += 1
            self.db.row = tuple(values)
            self.row = self.db.row
            return
        raise AssertionError(query)

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self.row


class _Connection:
    def __init__(self, db: _AccountDB) -> None:
        self.db = db

    def cursor(self) -> _Cursor:
        return _Cursor(self.db)

    @asynccontextmanager
    async def transaction(self):
        yield self


class _Pool:
    def __init__(self, db: _AccountDB) -> None:
        self.db = db

    @asynccontextmanager
    async def connection(self):
        yield _Connection(self.db)


class _AccountDB:
    def __init__(self, user: UserRecord, *, bump_before_update: bool = False) -> None:
        self.row = (
            user.id, user.username, user.password_hash, user.tenant_id,
            list(user.roles), list(user.org_scopes), user.is_active,
            user.created_at, user.updated_at, user.must_change_password,
            user.auth_version, user.version, user.last_login_at,
        )
        self.bump_before_update = bump_before_update
        self.pool = _Pool(self)


def _user() -> UserRecord:
    now = datetime.now(UTC)
    return UserRecord(
        id=uuid.uuid4(), username="alice", password_hash=hash_password("temporary password"),
        tenant_id="tenant-a", roles=("analyst",), is_active=True,
        must_change_password=True, auth_version=4, version=7,
        created_at=now, updated_at=now,
    )


@pytest.mark.asyncio
async def test_record_login_is_conditional_on_account_version() -> None:
    user = _user()
    db = _AccountDB(user, bump_before_update=True)
    store = PostgresUserStore(db)  # type: ignore[arg-type]
    recorded = await store.record_login(
        user.id, expected_version=user.version, expected_auth_version=user.auth_version
    )
    assert recorded is False
    assert db.row[12] is None


@pytest.mark.asyncio
async def test_self_service_password_change_rejects_racing_admin_reset() -> None:
    user = _user()
    db = _AccountDB(user, bump_before_update=True)
    store = PostgresUserStore(db)  # type: ignore[arg-type]
    updated = await store.change_password(
        user.id, "a different secure phrase 2026", expected_version=user.version
    )
    assert updated is None
    assert db.row[9] is True
    assert db.row[11] == user.version + 1


@pytest.mark.asyncio
async def test_self_service_password_change_updates_version_and_revokes_old_tokens() -> None:
    user = _user()
    db = _AccountDB(user)
    store = PostgresUserStore(db)  # type: ignore[arg-type]
    updated = await store.change_password(
        user.id, "a different secure phrase 2026", expected_version=user.version
    )
    assert updated is not None
    assert updated.must_change_password is False
    assert updated.version == user.version + 1
    assert updated.auth_version == user.auth_version + 1


@pytest.mark.asyncio
async def test_tenant_transfer_rechecks_last_login_inside_mutation_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _user().model_copy(
        update={"roles": ("admin",), "last_login_at": datetime.now(UTC)}
    )
    db = _AccountDB(user)
    store = UserManagementStore(db)  # type: ignore[arg-type]

    async def _ensure_partition(_meta_db: Any) -> None:
        return None

    monkeypatch.setattr(
        "semantic_layer.storage.user_management.ensure_current_admin_audit_partition",
        _ensure_partition,
    )
    actor = CallerContext(tenant_id="ops", user_id="root", roles=("platform_admin",), trace_id="tr_move")
    with pytest.raises(UserVersionConflictError, match="already been used"):
        await store.update_user(
            user.id, expected_version=user.version, actor=actor,
            admin_roles=("admin",), platform_roles=("platform_admin",),
            changes={"tenant_id": "tenant-b"}, reason="approved transfer",
        )
