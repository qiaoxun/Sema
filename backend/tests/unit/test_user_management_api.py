from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from semantic_layer.api.admin_router import _csv_safe_cell
from semantic_layer.auth.context import issue_access_token
from semantic_layer.config import Settings
from semantic_layer.main import create_app
from semantic_layer.storage.user_management import UserVersionConflictError
from semantic_layer.storage.users import UserPublic, UserRecord


class _ManagementFake:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.user = UserRecord(
            id=uuid.uuid4(), username="analyst", password_hash="hidden",
            tenant_id="tenant-a", roles=("analyst",), org_scopes=(),
            is_active=True, created_at=now, updated_at=now,
        )
        self.last_tenant: str | None = None
        self.create_called = False
        self.last_call: dict[str, Any] | None = None
        self.conflict = False

    async def list_users(self, **kwargs: Any) -> tuple[list[UserPublic], int]:
        self.last_tenant = kwargs["tenant_id"]
        if self.last_tenant and self.last_tenant != self.user.tenant_id:
            return [], 0
        return [self.user.to_public()], 1

    async def get_user(self, user_id: uuid.UUID, *, tenant_id: str | None = None) -> UserRecord | None:
        if user_id != self.user.id or (tenant_id and tenant_id != self.user.tenant_id):
            return None
        return self.user

    async def list_tenants(self) -> list[str]:
        return ["tenant-a", "tenant-b"]

    async def list_protected_roles(self) -> set[str]:
        return set()

    async def create_user(self, **kwargs: Any) -> UserRecord:
        self.create_called = True
        self.last_call = kwargs
        return self.user

    async def update_user(self, user_id: uuid.UUID, **kwargs: Any) -> UserRecord:
        self.last_call = {"user_id": user_id, **kwargs}
        if self.conflict:
            raise UserVersionConflictError(str(user_id))
        self.user = self.user.model_copy(
            update={**kwargs["changes"], "version": self.user.version + 1}
        )
        return self.user

    async def reset_password(self, user_id: uuid.UUID, **kwargs: Any) -> UserRecord:
        self.last_call = {"user_id": user_id, **kwargs}
        return self.user

    async def revoke_sessions(self, user_id: uuid.UUID, **kwargs: Any) -> UserRecord:
        self.last_call = {"user_id": user_id, **kwargs}
        return self.user


class _AuditFake:
    async def query(self, **kwargs: Any) -> Any:
        return {"items": [], "total": 0, "limit": kwargs["limit"], "offset": kwargs["offset"]}


def _settings() -> Settings:
    return Settings(
        meta_db_dsn="postgresql://semantic:semantic@localhost:5432/semantic_layer",
        master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        jwt_secret="user-management-api-test-secret-32-bytes",
    )


def _headers(settings: Settings, tenant: str, username: str, role: str) -> dict[str, str]:
    token, _ = issue_access_token(
        tenant_id=tenant, user_id=username, roles=(role,), settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


def _app(settings: Settings, store: _ManagementFake) -> TestClient:
    app = create_app(settings=settings)
    app.state.user_management_store = store
    app.state.admin_audit_store = _AuditFake()
    return TestClient(app)


def test_csv_audit_export_escapes_spreadsheet_formulas() -> None:
    for dangerous in ("=1+1", " +SUM(A1:A2)", "-2+3", "@SUM(1,2)", "\t=1+1"):
        assert _csv_safe_cell(dangerous) == "'" + dangerous
    assert _csv_safe_cell("ordinary reason") == "ordinary reason"


    settings = _settings()
    store = _ManagementFake()
    client = _app(settings, store)

    tenant_result = client.get(
        "/api/v1/admin/users?limit=25&offset=0",
        headers=_headers(settings, "tenant-a", "manager", "admin"),
    )
    assert tenant_result.status_code == 200
    assert store.last_tenant == "tenant-a"
    assert tenant_result.json()["total"] == 1

    platform_result = client.get(
        "/api/v1/admin/users?tenant_id=tenant-b",
        headers=_headers(settings, "ops", "root", "platform_admin"),
    )
    assert platform_result.status_code == 200
    assert store.last_tenant == "tenant-b"


def test_user_detail_hides_other_tenants_and_tenant_admin_cannot_grant_platform_role() -> None:
    settings = _settings()
    store = _ManagementFake()
    client = _app(settings, store)
    headers = _headers(settings, "tenant-b", "manager", "admin")

    hidden = client.get(f"/api/v1/admin/users/{store.user.id}", headers=headers)
    assert hidden.status_code == 404

    denied = client.post(
        "/api/v1/admin/users",
        headers=headers,
        json={
            "username": "newuser",
            "password": "a long secure phrase 2026",
            "roles": ["platform_admin"],
            "org_scopes": [],
        },
    )
    assert denied.status_code == 403
    assert store.create_called is False


def test_platform_admin_must_confirm_new_tenant_before_creation() -> None:
    settings = _settings()
    store = _ManagementFake()
    client = _app(settings, store)
    headers = _headers(settings, "ops", "root", "platform_admin")
    body = {
        "username": "newuser", "password": "a long secure phrase 2026",
        "tenant_id": "tenant-z", "roles": ["analyst"], "org_scopes": [],
    }

    unconfirmed = client.post("/api/v1/admin/users", headers=headers, json=body)
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["detail"]["error_code"] == "NEW_TENANT_CONFIRMATION_REQUIRED"
    assert store.create_called is False

    confirmed = client.post(
        "/api/v1/admin/users", headers=headers, json={**body, "confirm_new_tenant": True}
    )
    assert confirmed.status_code == 201
    assert store.create_called is True


def test_tenant_admin_update_requires_reason_for_disabling_and_uses_version() -> None:
    settings = _settings()
    store = _ManagementFake()
    client = _app(settings, store)
    headers = _headers(settings, "tenant-a", "manager", "admin")
    url = f"/api/v1/admin/users/{store.user.id}"

    unreasoned = client.patch(url, headers=headers, json={"version": 1, "is_active": False})
    assert unreasoned.status_code == 422
    assert store.last_call is None

    updated = client.patch(
        url,
        headers=headers,
        json={"version": 1, "roles": ["analyst", "auditor"], "org_scopes": ["apac"]},
    )
    assert updated.status_code == 200
    assert store.last_call is not None
    assert store.last_call["expected_version"] == 1
    assert store.last_call["changes"]["roles"] == ["analyst", "auditor"]
    assert updated.json()["version"] == 2

    store.conflict = True
    conflict = client.patch(url, headers=headers, json={"version": 2, "is_active": True})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["error_code"] == "USER_VERSION_CONFLICT"


def test_password_reset_and_session_revoke_require_reason_and_version() -> None:
    settings = _settings()
    store = _ManagementFake()
    client = _app(settings, store)
    headers = _headers(settings, "tenant-a", "manager", "admin")
    base = f"/api/v1/admin/users/{store.user.id}"

    short_reason = client.post(
        f"{base}/reset-password", headers=headers,
        json={"version": 1, "password": "a temporary secure phrase 2026", "reason": "short"},
    )
    assert short_reason.status_code == 422
    assert store.last_call is None

    reset = client.post(
        f"{base}/reset-password", headers=headers,
        json={"version": 1, "password": "a temporary secure phrase 2026", "reason": "support ticket 12345"},
    )
    assert reset.status_code == 200
    assert store.last_call is not None
    assert store.last_call["expected_version"] == 1
    assert store.last_call["reason"] == "support ticket 12345"

    revoked = client.post(
        f"{base}/revoke-sessions", headers=headers,
        json={"version": 1, "reason": "security review 123"},
    )
    assert revoked.status_code == 200
    assert store.last_call is not None
    assert store.last_call["expected_version"] == 1


    settings = _settings()
    store = _ManagementFake()
    client = _app(settings, store)

    denied = client.get(
        "/api/v1/admin/users/audit/export",
        headers=_headers(settings, "tenant-a", "admin", "admin"),
    )
    assert denied.status_code == 403

    exported = client.get(
        "/api/v1/admin/users/audit/export?format=csv",
        headers=_headers(settings, "ops", "root", "platform_admin"),
    )
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    assert exported.text.startswith("event_id,tenant_id,actor_tenant_id")
