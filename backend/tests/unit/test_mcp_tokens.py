from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from semantic_layer.auth.context import (
    AuthError,
    issue_access_token,
    verify_jwt_token,
)
from semantic_layer.config import Settings
from semantic_layer.main import create_app
from semantic_layer.storage.mcp_tokens import (
    McpTokenAlreadyRevokedError,
    McpTokenForbiddenError,
    McpTokenNotFoundError,
    McpTokenPage,
    McpTokenPublic,
    build_token_hint,
    compute_token_status,
    normalize_subject,
    normalize_token_name,
)

_JWT_SECRET = "test-jwt-secret-key-at-least-32-bytes-long!"
_MASTER_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _settings(*, jwt_secret: str | None = _JWT_SECRET) -> Settings:
    return Settings(
        meta_db_dsn="postgresql://unused",
        master_key=SecretStr(_MASTER_KEY),
        jwt_secret=SecretStr(jwt_secret) if jwt_secret else None,
        jwt_algorithms=("HS256",),
        admin_roles=("admin", "semantic_admin"),
        platform_admin_roles=("platform_admin",),
        tenant_delegable_roles=("viewer", "analyst", "auditor", "admin"),
        protected_user_roles=("platform_admin",),
        _env_file=None,
    )


class _FakeMcpTokenStore:
    def __init__(self) -> None:
        self.records: dict[UUID, McpTokenPublic] = {}
        self.touched: list[UUID] = []

    async def get_by_id(self, token_id: UUID) -> McpTokenPublic | None:
        rec = self.records.get(token_id)
        if rec is None:
            return None
        return rec.model_copy(
            update={
                "status": compute_token_status(
                    revoked_at=rec.revoked_at,
                    expires_at=rec.expires_at,
                )
            }
        )

    async def touch_last_used(self, token_id: UUID) -> None:
        self.touched.append(token_id)

    async def create(
        self,
        *,
        token_id: UUID,
        name: str,
        tenant_id: str,
        subject: str,
        roles: tuple[str, ...],
        org_scopes: tuple[str, ...],
        token_prefix: str,
        expires_at: datetime | None,
        actor_tenant_id: str,
        actor_user_id: str,
        trace_id: str,
    ) -> McpTokenPublic:
        now = datetime.now(UTC)
        rec = McpTokenPublic(
            id=token_id,
            name=name,
            tenant_id=tenant_id,
            subject=subject,
            roles=tuple(roles),
            org_scopes=tuple(org_scopes),
            token_prefix=token_prefix,
            expires_at=expires_at,
            created_by=actor_user_id,
            created_at=now,
            revoked_at=None,
            revoked_by=None,
            last_used_at=None,
            status=compute_token_status(revoked_at=None, expires_at=expires_at, now=now),
        )
        self.records[token_id] = rec
        return rec

    async def revoke(
        self,
        *,
        token_id: UUID,
        actor_tenant_id: str,
        actor_user_id: str,
        platform_admin: bool,
        trace_id: str,
    ) -> McpTokenPublic:
        rec = self.records.get(token_id)
        if rec is None:
            raise McpTokenNotFoundError("MCP token not found")
        if not platform_admin and rec.tenant_id != actor_tenant_id:
            raise McpTokenForbiddenError("Resource belongs to another tenant")
        if rec.revoked_at is not None:
            raise McpTokenAlreadyRevokedError("MCP token is already revoked")
        updated = rec.model_copy(
            update={
                "revoked_at": datetime.now(UTC),
                "revoked_by": actor_user_id,
                "status": "revoked",
            }
        )
        self.records[token_id] = updated
        return updated

    async def list_tokens(
        self,
        *,
        caller_tenant_id: str,
        platform_admin: bool,
        tenant_id: str | None = None,
        status: str = "all",
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> McpTokenPage:
        items = list(self.records.values())
        if not platform_admin:
            if tenant_id and tenant_id != caller_tenant_id:
                raise McpTokenForbiddenError("Resource belongs to another tenant")
            items = [item for item in items if item.tenant_id == caller_tenant_id]
        elif tenant_id:
            items = [item for item in items if item.tenant_id == tenant_id]
        if status != "all":
            items = [item for item in items if item.status == status]
        if search:
            needle = search.lower()
            items = [
                item
                for item in items
                if needle in item.name.lower() or needle in item.subject.lower()
            ]
        return McpTokenPage(
            items=items[offset : offset + limit],
            total=len(items),
            limit=limit,
            offset=offset,
        )


def _mint_admin_jwt(
    settings: Settings,
    *,
    tenant_id: str = "tenant_a",
    user_id: str = "alice",
    roles: tuple[str, ...] = ("admin",),
) -> str:
    token, _ = issue_access_token(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        settings=settings,
    )
    return token


def _build_client(settings: Settings, store: _FakeMcpTokenStore) -> TestClient:
    app = create_app(settings=settings)
    app.state.settings = settings
    app.state.mcp_token_store = store
    return TestClient(app)


def test_mcp_token_helpers_and_status() -> None:
    assert normalize_token_name("  BI Bot  ") == "BI Bot"
    assert normalize_subject("agent-sales:prod") == "agent-sales:prod"
    with pytest.raises(ValueError):
        normalize_token_name("   ")
    with pytest.raises(ValueError):
        normalize_subject("bad subject with spaces")
    assert build_token_hint("header.payload.sig12345") == "...sig12345"

    now = datetime.now(UTC)
    assert compute_token_status(revoked_at=None, expires_at=None, now=now) == "active"
    assert (
        compute_token_status(revoked_at=None, expires_at=now + timedelta(days=1), now=now)
        == "active"
    )
    assert (
        compute_token_status(revoked_at=None, expires_at=now - timedelta(seconds=1), now=now)
        == "expired"
    )
    assert compute_token_status(revoked_at=now, expires_at=None, now=now) == "revoked"


def test_issue_and_verify_mcp_token_claims() -> None:
    settings = _settings()
    token_id = uuid4()
    token, ttl = issue_access_token(
        tenant_id="tenant_a",
        user_id="agent-bot",
        roles=("analyst",),
        org_scopes=("east",),
        settings=settings,
        ttl_sec=3600,
        auth_type="mcp_token",
        token_id=token_id,
    )
    assert ttl == 3600
    caller = verify_jwt_token(token, settings)
    assert caller.auth_type == "mcp_token"
    assert caller.mcp_token_id == token_id
    assert caller.tenant_id == "tenant_a"
    assert caller.user_id == "agent-bot"
    assert caller.roles == ("analyst",)
    assert caller.org_scopes == ("east",)

    bad_jwt = jwt.encode(
        {
            "tenant_id": "tenant_a",
            "sub": "agent-bot",
            "auth_type": "mcp_token",
            "jti": "not-a-uuid",
            "exp": int(datetime.now(UTC).timestamp()) + 300,
        },
        _JWT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        verify_jwt_token(bad_jwt, settings)


def test_mcp_token_create_list_use_scope_and_revoke() -> None:
    settings = _settings()
    store = _FakeMcpTokenStore()
    client = _build_client(settings, store)

    tenant_admin_jwt = _mint_admin_jwt(settings, tenant_id="tenant_a", roles=("admin",))
    admin_headers = {"Authorization": f"Bearer {tenant_admin_jwt}"}

    opts = client.get("/api/v1/admin/mcp-tokens/options", headers=admin_headers)
    assert opts.status_code == 200
    opts_body: dict[str, Any] = opts.json()
    assert opts_body["can_select_tenant"] is False
    assert opts_body["default_tenant_id"] == "tenant_a"
    assert opts_body["hs256_enabled"] is True
    assert "platform_admin" not in opts_body["allowed_roles"]

    # Tenant admin cannot mint token for another tenant or assign platform_admin.
    cross_tenant = client.post(
        "/api/v1/admin/mcp-tokens",
        headers=admin_headers,
        json={
            "name": "Cross",
            "subject": "agent-x",
            "tenant_id": "tenant_b",
            "roles": ["analyst"],
            "expires_in": "30d",
        },
    )
    assert cross_tenant.status_code == 403

    escalated = client.post(
        "/api/v1/admin/mcp-tokens",
        headers=admin_headers,
        json={
            "name": "Bad Role",
            "subject": "agent-esc",
            "roles": ["platform_admin"],
            "expires_in": "30d",
        },
    )
    assert escalated.status_code == 403

    # Create valid agent token (even with admin role, it must stay blocked from /api/v1/admin/*).
    created = client.post(
        "/api/v1/admin/mcp-tokens",
        headers=admin_headers,
        json={
            "name": "Sales Agent",
            "subject": "agent-sales",
            "roles": ["analyst", "admin"],
            "org_scopes": ["east"],
            "expires_in": "30d",
        },
    )
    assert created.status_code == 201
    created_body = created.json()
    raw_mcp_jwt = created_body["token"]
    token_id = UUID(created_body["record"]["id"])
    assert created_body["record"]["status"] == "active"
    assert created_body["record"]["expires_at"] is not None

    mcp_headers = {"Authorization": f"Bearer {raw_mcp_jwt}"}

    # Allowed on /api/v1/auth/me and /api/v1/agent/ping.
    me_resp = client.get("/api/v1/auth/me", headers=mcp_headers)
    assert me_resp.status_code == 200
    assert me_resp.json()["user_id"] == "agent-sales"
    assert token_id in store.touched

    ping_resp = client.get("/api/v1/agent/ping", headers=mcp_headers)
    assert ping_resp.status_code == 200

    # Blocked from /api/v1/admin/* even though the token carries `admin` role.
    blocked_admin = client.get("/api/v1/admin/mcp-tokens", headers=mcp_headers)
    assert blocked_admin.status_code == 403
    assert blocked_admin.json()["detail"]["error_code"] == "MCP_TOKEN_SCOPE_FORBIDDEN"

    # Revoke immediately invalidates the token.
    revoked = client.post(f"/api/v1/admin/mcp-tokens/{token_id}/revoke", headers=admin_headers)
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"

    revoked_twice = client.post(
        f"/api/v1/admin/mcp-tokens/{token_id}/revoke", headers=admin_headers
    )
    assert revoked_twice.status_code == 409

    after_revoke = client.get("/api/v1/agent/ping", headers=mcp_headers)
    assert after_revoke.status_code == 401
    assert after_revoke.json()["detail"]["error_code"] == "MCP_TOKEN_REVOKED"


def test_platform_admin_cross_tenant_and_never_expire() -> None:
    settings = _settings()
    store = _FakeMcpTokenStore()
    client = _build_client(settings, store)

    plat_jwt = _mint_admin_jwt(
        settings, tenant_id="default", user_id="root", roles=("admin", "platform_admin")
    )
    tenant_b_jwt = _mint_admin_jwt(
        settings, tenant_id="tenant_b", user_id="bob", roles=("admin",)
    )

    created = client.post(
        "/api/v1/admin/mcp-tokens",
        headers={"Authorization": f"Bearer {plat_jwt}"},
        json={
            "name": "Forever Bot",
            "subject": "agent-forever",
            "tenant_id": "tenant_a",
            "roles": ["analyst"],
            "expires_in": "never",
        },
    )
    assert created.status_code == 201
    record = created.json()["record"]
    assert record["expires_at"] is None
    assert record["tenant_id"] == "tenant_a"

    decoded = jwt.decode(
        created.json()["token"],
        _JWT_SECRET,
        algorithms=["HS256"],
    )
    assert "exp" in decoded
    assert decoded["exp"] - decoded["iat"] == 10 * 365 * 86_400

    # Tenant B admin cannot revoke tenant A token or list tenant A tokens.
    forbidden_list = client.get(
        "/api/v1/admin/mcp-tokens?tenant_id=tenant_a",
        headers={"Authorization": f"Bearer {tenant_b_jwt}"},
    )
    assert forbidden_list.status_code == 403

    forbidden_revoke = client.post(
        f"/api/v1/admin/mcp-tokens/{record['id']}/revoke",
        headers={"Authorization": f"Bearer {tenant_b_jwt}"},
    )
    assert forbidden_revoke.status_code == 403


def test_regular_user_cannot_manage_mcp_tokens() -> None:
    settings = _settings()
    store = _FakeMcpTokenStore()
    client = _build_client(settings, store)

    viewer_jwt = _mint_admin_jwt(settings, tenant_id="tenant_a", user_id="v", roles=("viewer",))
    resp = client.get("/api/v1/admin/mcp-tokens", headers={"Authorization": f"Bearer {viewer_jwt}"})
    assert resp.status_code == 403
