from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from semantic_layer.auth.passwords import hash_password
from semantic_layer.config import Settings
from semantic_layer.main import create_app
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.storage.migrations import discover_migrations
from semantic_layer.storage.user_management import LastAdminError, UserManagementStore
from semantic_layer.storage.user_validation import (
    normalize_org_scopes,
    normalize_tenant_id,
    normalize_username,
    validate_password,
)
from semantic_layer.storage.users import UserRecord


def test_username_is_canonical_lowercase_with_safe_identifier_shape() -> None:
    assert normalize_username(" Alice_01 ") == "alice_01"
    for invalid in ("ab", "-alice", "alice-", "alice smith", "alice@host", "a" * 65):
        with pytest.raises(ValueError):
            normalize_username(invalid)


def test_tenant_ids_are_normalized_and_validated() -> None:
    assert normalize_tenant_id(" Tenant-A ") == "tenant-a"
    for invalid in ("", "has space", "-bad", "a" * 65):
        with pytest.raises(ValueError):
            normalize_tenant_id(invalid)


def test_password_policy_allows_unicode_spaces_but_rejects_weak_values() -> None:
    assert validate_password("correct horse battery staple") == "correct horse battery staple"
    assert validate_password("密碼 with space 2026") == "密碼 with space 2026"
    for invalid in ("short", "password123", "123456789012", "a" * 257):
        with pytest.raises(ValueError):
            validate_password(invalid)
    with pytest.raises(ValueError):
        validate_password("alice-secret-phrase", username="Alice")


def test_org_scopes_are_trimmed_deduplicated_and_bounded() -> None:
    assert normalize_org_scopes([" apac ", "apac", "finance/east:1"]) == (
        "apac",
        "finance/east:1",
    )
    for invalid in (["bad*scope"], ["x" * 129], [""], ["ok"] * 101):
        with pytest.raises(ValueError):
            normalize_org_scopes(invalid)


def test_user_management_migration_adds_account_state_and_case_normalization_guard() -> None:
    migrations = discover_migrations()
    migration = next(m for m in migrations if m.version == "004_user_management")
    normalized = " ".join(migration.sql.lower().split())
    assert "must_change_password" in normalized
    assert "auth_version" in normalized
    assert "last_login_at" in normalized
    assert "version" in normalized
    assert "lower(username)" in normalized
    assert "raise exception" in normalized
    assert "update users set username" not in normalized


def test_admin_audit_migration_is_monthly_partitioned_and_secret_free() -> None:
    migration = next(m for m in discover_migrations() if m.version == "005_admin_audit")
    normalized = " ".join(migration.sql.lower().split())
    assert "create table if not exists admin_audit_events" in normalized
    assert "partition by range (created_at)" in normalized
    assert "actor_user_id" in normalized and "target_user_id" in normalized
    assert "before_state" in normalized and "after_state" in normalized
    assert "password_hash" not in normalized and "access_token" not in normalized
    assert "before update or delete on admin_audit_events" in normalized


def test_shared_login_limiter_migration_stores_only_opaque_keys() -> None:
    migration = next(m for m in discover_migrations() if m.version == "006_login_rate_limits")
    normalized = " ".join(migration.sql.lower().split())
    assert "create table if not exists login_rate_limits" in normalized
    assert "bucket_key text primary key" in normalized
    assert "updated_at" in normalized


class _ForcedChangeStore:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.user = UserRecord(
            id=uuid.uuid4(),
            username="alice",
            password_hash=hash_password("temporary password"),
            tenant_id="acme",
            roles=("analyst",),
            org_scopes=(),
            is_active=True,
            must_change_password=True,
            created_at=now,
            updated_at=now,
        )

    async def get_by_username(self, username: str) -> UserRecord | None:
        return self.user if username.strip().lower() == self.user.username else None

    async def get_by_id(self, user_id: uuid.UUID) -> UserRecord | None:
        return self.user if user_id == self.user.id else None

    async def record_login(
        self, user_id: uuid.UUID, *, expected_version: int, expected_auth_version: int
    ) -> bool:
        if (
            user_id != self.user.id or not self.user.is_active
            or self.user.version != expected_version
            or self.user.auth_version != expected_auth_version
        ):
            return False
        self.user = self.user.model_copy(update={"last_login_at": datetime.now(UTC)})
        return True

    async def change_password(
        self,
        user_id: uuid.UUID,
        password: str,
        *,
        expected_version: int,
        actor: Any,
    ) -> UserRecord | None:
        _ = actor
        if user_id != self.user.id or expected_version != self.user.version:
            return None
        self.user = self.user.model_copy(
            update={
                "password_hash": hash_password(password),
                "must_change_password": False,
                "auth_version": self.user.auth_version + 1,
                "version": self.user.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        return self.user


def test_forced_password_change_blocks_tools_and_revokes_old_token() -> None:
    settings = Settings(
        meta_db_dsn="postgresql://semantic:semantic@localhost:5432/semantic_layer",
        master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        jwt_secret="semantic-layer-unit-test-secret-32-bytes",
        login_token_ttl_sec=3600,
    )
    app = create_app(settings=settings)
    store = _ForcedChangeStore()
    app.state.user_store = store
    app.state.user_management_store = store
    app.state.login_rate_limiter = InMemoryRateLimiter()
    client = TestClient(app)

    login = client.post(
        "/api/v1/auth/login",
        json={"username": "Alice", "password": "temporary password"},
    )
    assert login.status_code == 200
    old_token = login.json()["access_token"]
    assert login.json()["expires_in"] == 600
    assert login.json()["caller"]["must_change_password"] is True
    auth = {"Authorization": f"Bearer {old_token}"}

    assert client.get("/api/v1/auth/me", headers=auth).status_code == 200
    blocked = client.get("/api/v1/agent/ping", headers=auth)
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["error_code"] == "PASSWORD_CHANGE_REQUIRED"

    changed = client.post(
        "/api/v1/auth/change-password",
        headers=auth,
        json={
            "current_password": "temporary password",
            "new_password": "new and strong phrase 2026",
        },
    )
    assert changed.status_code == 200
    assert changed.json()["caller"]["must_change_password"] is False
    new_token = changed.json()["access_token"]
    assert client.get("/api/v1/auth/me", headers=auth).status_code == 401
    assert client.get(
        "/api/v1/agent/ping",
        headers={"Authorization": f"Bearer {new_token}"},
    ).status_code == 200


class _AdminCountCursor:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self.rows = rows

    async def execute(self, query: str) -> None:
        assert "SELECT id, tenant_id, roles, is_active FROM users" in query

    async def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows


@pytest.mark.asyncio
async def test_last_active_tenant_admin_cannot_be_demoted() -> None:
    now = datetime.now(UTC)
    admin = UserRecord(
        id=uuid.uuid4(), username="admin", password_hash="hidden", tenant_id="tenant-a",
        roles=("admin",), is_active=True, created_at=now, updated_at=now,
    )
    store = UserManagementStore(object())  # type: ignore[arg-type]
    cursor = _AdminCountCursor([(admin.id, "tenant-a", ["admin"], True)])
    with pytest.raises(LastAdminError, match="last active tenant administrator"):
        await store._protect_last_admin(
            cursor, admin, ("analyst",), "tenant-a", True, ("admin",), ("platform_admin",)
        )
    with pytest.raises(LastAdminError, match="last active tenant administrator"):
        await store._protect_last_admin(
            cursor, admin, ("admin",), "tenant-b", True, ("admin",), ("platform_admin",)
        )

    cursor.rows.append((uuid.uuid4(), "tenant-a", ["semantic_admin"], True))
    await store._protect_last_admin(
        cursor, admin, ("analyst",), "tenant-a", True,
        ("admin", "semantic_admin"), ("platform_admin",)
    )


@pytest.mark.asyncio
async def test_last_active_platform_admin_cannot_be_demoted() -> None:
    now = datetime.now(UTC)
    admin = UserRecord(
        id=uuid.uuid4(), username="root", password_hash="hidden", tenant_id="ops",
        roles=("platform_admin",), is_active=True, created_at=now, updated_at=now,
    )
    store = UserManagementStore(object())  # type: ignore[arg-type]
    cursor = _AdminCountCursor([(admin.id, "ops", ["platform_admin"], True)])
    with pytest.raises(LastAdminError, match="last active platform administrator"):
        await store._protect_last_admin(
            cursor, admin, ("analyst",), "ops", True, ("admin",), ("platform_admin",)
        )
