from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Self

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from semantic_layer.auth.context import issue_access_token
from semantic_layer.auth.crypto import CredentialCipher
from semantic_layer.config import Settings
from semantic_layer.main import create_app
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.storage.admin_audit import AdminAuditEvent, AdminAuditPage
from semantic_layer.storage.migrations import discover_migrations
from semantic_layer.storage.system_settings import (
    SETTING_SPEC_BY_KEY,
    SYSTEM_SETTINGS_AUDIT_ACTION,
    SYSTEM_SETTINGS_TARGET,
    SystemSettingsStore,
    apply_runtime_settings,
)

_JWT_SECRET = "system-settings-test-jwt-secret-32-bytes"
_MASTER_KEY_B64 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _settings(**overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "meta_db_dsn": "postgresql://user:pass@localhost:5432/meta",
        "master_key": _MASTER_KEY_B64,
        "jwt_secret": _JWT_SECRET,
        "admin_roles": ("admin", "semantic_admin"),
        "platform_admin_roles": ("platform_admin",),
        "hide_sql_roles": ("masked_analyst",),
        "unbounded_scan_roles": ("power_analyst",),
        "mcp_allowed_hosts": ["testserver", "localhost", "localhost:*"],
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _bearer_headers(
    settings: Settings,
    *,
    tenant_id: str = "default",
    user_id: str = "platform-root",
    roles: tuple[str, ...] = ("admin", "platform_admin"),
) -> dict[str, str]:
    token, _ = issue_access_token(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


class _FakeCursor:
    def __init__(self, db: _FakeMetaDB) -> None:
        self._db = db
        self._results: list[tuple[Any, ...]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        sql_text = " ".join(query.split())
        if sql_text.startswith("SELECT date_trunc"):
            self._results = [(datetime.now(UTC),)]
            return
        if sql_text.startswith("SELECT to_regclass"):
            self._results = [("admin_audit_events_current",)]
            return
        if sql_text.startswith("SELECT pg_advisory_xact_lock"):
            self._results = [(None,)]
            return
        if sql_text.startswith("INSERT INTO system_settings"):
            self._results = []
            return
        if sql_text.startswith("SELECT overrides, encrypted_secrets"):
            row = self._db.row
            self._results = [
                (
                    dict(row["overrides"]),
                    dict(row["encrypted_secrets"]),
                    row["version"],
                    row["updated_at"],
                    row["updated_by"],
                )
            ]
            return
        if sql_text.startswith("UPDATE system_settings"):
            overrides_json, secrets_json, actor_user_id = params
            self._db.row["overrides"] = json.loads(overrides_json)
            self._db.row["encrypted_secrets"] = json.loads(secrets_json)
            self._db.row["version"] += 1
            self._db.row["updated_at"] = datetime.now(UTC)
            self._db.row["updated_by"] = actor_user_id
            row = self._db.row
            self._results = [(row["version"], row["updated_at"], row["updated_by"])]
            return
        if sql_text.startswith("INSERT INTO admin_audit_events"):
            (
                event_id,
                tenant_id,
                actor_tenant_id,
                actor_user_id,
                target_user_id,
                target_username,
                action,
                before_json,
                after_json,
                reason,
                trace_id,
                outcome,
            ) = params
            self._db.audit_events.append(
                AdminAuditEvent(
                    event_id=event_id if isinstance(event_id, uuid.UUID) else uuid.UUID(str(event_id)),
                    tenant_id=tenant_id,
                    actor_tenant_id=actor_tenant_id,
                    actor_user_id=actor_user_id,
                    target_user_id=target_user_id,
                    target_username=target_username,
                    action=action,
                    before_state=json.loads(before_json) if before_json else None,
                    after_state=json.loads(after_json) if after_json else None,
                    reason=reason,
                    trace_id=trace_id,
                    outcome=outcome,
                    created_at=datetime.now(UTC),
                )
            )
            self._results = []
            return
        if sql_text.startswith("SELECT pg_notify"):
            self._db.notifications.append(params)
            self._results = [(None,)]
            return
        self._results = []

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self._results[0] if self._results else None


class _FakeTransaction:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _FakeConnection:
    def __init__(self, db: _FakeMetaDB) -> None:
        self._db = db

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._db)

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()


class _FakePool:
    def __init__(self, db: _FakeMetaDB) -> None:
        self._db = db

    def connection(self) -> _FakeConnection:
        return _FakeConnection(self._db)


class _FakeMetaDB:
    def __init__(self) -> None:
        self.dsn = "postgresql://fake"
        self.row: dict[str, Any] = {
            "overrides": {},
            "encrypted_secrets": {},
            "version": 1,
            "updated_at": None,
            "updated_by": "bootstrap",
        }
        self.audit_events: list[AdminAuditEvent] = []
        self.notifications: list[tuple[Any, ...]] = []
        self.pool = _FakePool(self)


class _FakeAdminAuditStore:
    def __init__(self, db: _FakeMetaDB) -> None:
        self._db = db
        self._retention_days = 365

    def update_retention_days(self, retention_days: int) -> None:
        self._retention_days = retention_days

    async def query(
        self,
        *,
        caller_tenant_id: str,
        platform_admin: bool,
        target_username: str | None = None,
        action: str | None = None,
        limit: int = 25,
        offset: int = 0,
        **_: Any,
    ) -> AdminAuditPage:
        items = list(reversed(self._db.audit_events))
        if target_username is not None:
            items = [e for e in items if e.target_username == target_username]
        if action is not None:
            items = [e for e in items if e.action == action]
        sliced = items[offset : offset + limit]
        return AdminAuditPage(items=sliced, total=len(items), limit=limit, offset=offset)


def _no_lifespan(app: FastAPI) -> None:
    @asynccontextmanager
    async def empty(_app: FastAPI):
        yield

    app.router.lifespan_context = empty


def _build_test_client(env_settings: Settings) -> tuple[TestClient, FastAPI, _FakeMetaDB]:
    app = create_app(settings=env_settings)
    _no_lifespan(app)
    db = _FakeMetaDB()
    cipher = CredentialCipher.from_settings(env_settings)
    store = SystemSettingsStore(db, cipher)  # type: ignore[arg-type]
    audit_store = _FakeAdminAuditStore(db)

    updated_runtime: list[tuple[Any, float, float, bool]] = []
    published_clients: list[Any] = []
    rate_limits: list[tuple[int, float]] = []

    app.state.settings = env_settings
    app.state.env_settings = env_settings
    app.state.boot_settings = env_settings
    app.state.meta_db = db
    app.state.cipher = cipher
    app.state.system_settings_store = store
    app.state.admin_audit_store = audit_store
    app.state.embedding_client = EmbeddingClient.from_settings(env_settings)
    app.state.pool_manager = SimpleNamespace(strict_readonly=env_settings.strict_readonly_check)
    app.state.agent_service = SimpleNamespace(
        update_runtime_config=lambda **kw: updated_runtime.append(
            (kw["embedding_client"], kw["w_vec"], kw["w_bm25"], kw["strict_readonly"])
        )
    )
    app.state.model_publisher = SimpleNamespace(
        update_embedding_client=lambda client: published_clients.append(client)
    )
    app.state.login_rate_limiter = SimpleNamespace(
        update_limits=lambda **kw: rate_limits.append((kw["capacity"], kw["refill_per_sec"]))
    )
    app.state._test_spy = {
        "runtime": updated_runtime,
        "publisher": published_clients,
        "rate_limits": rate_limits,
    }
    return TestClient(app), app, db


def test_setting_specs_cover_every_field_in_settings() -> None:
    assert set(SETTING_SPEC_BY_KEY) == set(Settings.model_fields)


def test_migration_007_system_settings_discovered() -> None:
    migration = next(m for m in discover_migrations() if m.version == "007_system_settings")
    assert "CREATE TABLE IF NOT EXISTS system_settings" in migration.sql
    assert "encrypted_secrets" in migration.sql


def test_system_settings_requires_platform_admin_role() -> None:
    env_settings = _settings()
    client, _, _ = _build_test_client(env_settings)

    tenant_admin_headers = _bearer_headers(env_settings, tenant_id="tenant_a", roles=("admin",))
    analyst_headers = _bearer_headers(env_settings, tenant_id="tenant_a", roles=("analyst",))

    for headers in (tenant_admin_headers, analyst_headers):
        res = client.get("/api/v1/admin/system-settings", headers=headers)
        assert res.status_code == 403
        assert res.json()["detail"]["error_code"] == "PLATFORM_ADMIN_REQUIRED"

        put_res = client.put(
            "/api/v1/admin/system-settings",
            headers=headers,
            json={
                "version": 1,
                "updates": {"search_w_vec": 0.7},
                "reset_keys": [],
                "secret_updates": {},
                "reason": "Testing access control enforcement",
            },
        )
        assert put_res.status_code == 403
        assert put_res.json()["detail"]["error_code"] == "PLATFORM_ADMIN_REQUIRED"


def test_system_settings_get_put_hot_reload_secrets_and_audit() -> None:
    env_settings = _settings(embed_api_key="env-secret-value")
    client, app, db = _build_test_client(env_settings)
    headers = _bearer_headers(env_settings)

    initial = client.get("/api/v1/admin/system-settings", headers=headers)
    assert initial.status_code == 200
    body = initial.json()
    assert body["version"] == 1
    assert body["pending_restart_keys"] == []

    items = {item["key"]: item for item in body["items"]}
    assert items["embed_api_key"]["secret"] is True
    assert items["embed_api_key"]["editable"] is True
    assert items["embed_api_key"]["value"] is None
    assert items["embed_api_key"]["configured"] is True
    assert items["jwt_secret"]["editable"] is False
    assert items["jwt_secret"]["value"] is None
    assert items["jwt_secret"]["configured"] is True
    assert items["meta_db_dsn"]["editable"] is False
    assert items["meta_db_dsn"]["value"] is None

    update_res = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 1,
            "updates": {
                "search_w_vec": 0.75,
                "search_w_bm25": 0.25,
                "strict_readonly_check": False,
                "log_level": "DEBUG",
                "cors_allowed_origins": ["https://console.example.com"],
            },
            "reset_keys": [],
            "secret_updates": {"embed_api_key": "new-live-api-key"},
            "reason": "Tune search weights, enable debug logs, and rotate embed key",
        },
    )
    assert update_res.status_code == 200
    updated = update_res.json()
    assert updated["version"] == 2
    assert updated["pending_restart_keys"] == ["cors_allowed_origins"]

    updated_items = {item["key"]: item for item in updated["items"]}
    assert updated_items["search_w_vec"]["value"] == 0.75
    assert updated_items["search_w_vec"]["modified"] is True
    assert updated_items["cors_allowed_origins"]["restart_pending"] is True
    assert updated_items["embed_api_key"]["value"] is None
    assert updated_items["embed_api_key"]["configured"] is True
    assert updated_items["embed_api_key"]["modified"] is True

    # Hot runtime apply propagated cleanly without revealing secret in DB JSON
    assert app.state.settings.search_w_vec == 0.75
    assert app.state.settings.embed_api_key.get_secret_value() == "new-live-api-key"
    assert app.state.pool_manager.strict_readonly is False
    assert app.state._test_spy["runtime"][-1][1:] == (0.75, 0.25, False)
    assert "new-live-api-key" not in json.dumps(db.row["encrypted_secrets"])
    assert db.notifications[-1][1] == "2"

    # Immutable audit log wrote redacted state without plaintext secrets
    audit_res = client.get("/api/v1/admin/system-settings/audit-events", headers=headers)
    assert audit_res.status_code == 200
    audit_items = audit_res.json()["items"]
    assert len(audit_items) == 1
    ev = audit_items[0]
    assert ev["target_username"] == SYSTEM_SETTINGS_TARGET
    assert ev["action"] == SYSTEM_SETTINGS_AUDIT_ACTION
    assert ev["after_state"]["search_w_vec"] == 0.75
    assert ev["after_state"]["embed_api_key"] == "[configured]"
    assert "new-live-api-key" not in json.dumps(ev)

    # Optimistic concurrency conflict (409) when reusing stale version=1
    conflict_res = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 1,
            "updates": {"search_w_vec": 0.5},
            "reset_keys": [],
            "secret_updates": {},
            "reason": "Stale client attempt should return 409 conflict",
        },
    )
    assert conflict_res.status_code == 409
    assert conflict_res.json()["detail"]["error_code"] == "VERSION_CONFLICT"

    # Clear secret explicitly + reset cors_allowed_origins back to env default
    clear_res = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 2,
            "updates": {},
            "reset_keys": ["cors_allowed_origins"],
            "secret_updates": {"embed_api_key": None},
            "reason": "Revert CORS to env default and clear embedding API key",
        },
    )
    assert clear_res.status_code == 200
    cleared = clear_res.json()
    assert cleared["pending_restart_keys"] == []
    cleared_items = {item["key"]: item for item in cleared["items"]}
    assert cleared_items["embed_api_key"]["configured"] is False
    assert app.state.settings.embed_api_key is None


def test_system_settings_validation_and_self_lockout_protection() -> None:
    env_settings = _settings()
    client, _, _ = _build_test_client(env_settings)
    headers = _bearer_headers(env_settings)

    # 1. Self-lockout protection on platform_admin_roles
    lockout = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 1,
            "updates": {"platform_admin_roles": ["other_super_role"]},
            "reset_keys": [],
            "secret_updates": {},
            "reason": "Accidentally removing my own platform admin role",
        },
    )
    assert lockout.status_code == 422
    assert lockout.json()["detail"]["error_code"] == "SELF_LOCKOUT_FORBIDDEN"

    # 2. Read-only field mutation rejected
    readonly = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 1,
            "updates": {"port": 9999},
            "reset_keys": [],
            "secret_updates": {},
            "reason": "Attempt to edit boot-only listening port",
        },
    )
    assert readonly.status_code == 422
    assert readonly.json()["detail"]["error_code"] == "READ_ONLY_SETTING"

    # 3. Zero search weights rejected
    bad_weights = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 1,
            "updates": {"search_w_vec": 0.0, "search_w_bm25": 0.0},
            "reset_keys": [],
            "secret_updates": {},
            "reason": "Attempt to zero out both search fusion weights",
        },
    )
    assert bad_weights.status_code == 422
    assert bad_weights.json()["detail"]["error_code"] == "INVALID_SEARCH_WEIGHTS"

    # 4. Pool min > max rejected
    bad_pools = client.put(
        "/api/v1/admin/system-settings",
        headers=headers,
        json={
            "version": 1,
            "updates": {"warehouse_pool_min_size": 10, "warehouse_pool_max_size": 4},
            "reset_keys": [],
            "secret_updates": {},
            "reason": "Attempt to set min warehouse pool size above max",
        },
    )
    assert bad_pools.status_code == 422
    assert bad_pools.json()["detail"]["error_code"] == "INVALID_POOL_BOUNDS"


def test_embedding_connectivity_endpoint_validates_and_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_settings = _settings()
    client, _, _ = _build_test_client(env_settings)
    headers = _bearer_headers(env_settings)

    bad_url = client.post(
        "/api/v1/admin/system-settings/test-embedding",
        headers=headers,
        json={"embed_base_url": "ftp://invalid.local/v1"},
    )
    assert bad_url.status_code == 200
    assert bad_url.json()["ok"] is False
    assert bad_url.json()["error_reason"] == "invalid_url"

    async def fake_embed_documents(self: EmbeddingClient, texts: list[str]) -> list[list[float]]:
        assert texts == ["semantic-layer connectivity probe"]
        return [[0.1] * self._expected_dim]

    monkeypatch.setattr(EmbeddingClient, "embed_documents", fake_embed_documents)
    ok_res = client.post(
        "/api/v1/admin/system-settings/test-embedding",
        headers=headers,
        json={
            "embed_base_url": "http://localhost:8080/v1",
            "embed_model": "BAAI/bge-m3",
            "embed_dim": 128,
            "embed_api_key": "probe-key",
        },
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["ok"] is True
    assert ok_res.json()["dimension"] == 128


def test_apply_runtime_settings_replaces_app_state() -> None:
    base = _settings(log_level="INFO", strict_readonly_check=True)
    updated = _settings(
        log_level="WARNING",
        strict_readonly_check=False,
        search_w_vec=0.8,
        search_w_bm25=0.2,
        login_rate_limit_max_attempts=20,
        login_rate_limit_window_sec=120,
        admin_audit_retention_days=180,
    )
    spy_rate: list[tuple[int, float]] = []
    spy_retention: list[int] = []
    app_state = SimpleNamespace(
        settings=base,
        embedding_client=None,
        agent_service=SimpleNamespace(update_runtime_config=lambda **_: None),
        model_publisher=SimpleNamespace(update_embedding_client=lambda _: None),
        pool_manager=SimpleNamespace(strict_readonly=True),
        login_rate_limiter=SimpleNamespace(
            update_limits=lambda **kw: spy_rate.append((kw["capacity"], kw["refill_per_sec"]))
        ),
        admin_audit_store=SimpleNamespace(
            update_retention_days=lambda days: spy_retention.append(days)
        ),
    )

    apply_runtime_settings(app_state, updated)
    assert app_state.settings.log_level == "WARNING"
    assert app_state.pool_manager.strict_readonly is False
    assert spy_rate == [(20, 20 / 120)]
    assert spy_retention == [180]
    _ = httpx  # keep import intentional if needed
