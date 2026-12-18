from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Self

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from typer.testing import CliRunner

from semantic_layer.api import auth_router
from semantic_layer.auth.passwords import dummy_verify, hash_password, verify_password
from semantic_layer.cli import semanticctl
from semantic_layer.config import Settings
from semantic_layer.main import create_app
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.storage.migrations import discover_migrations
from semantic_layer.storage.users import (
    DuplicateUsernameError,
    PostgresUserStore,
    UserPublic,
    UserRecord,
    ensure_bootstrap_admin,
)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "meta_db_dsn": "postgresql://semantic:semantic@localhost:5432/semantic_layer",
        "master_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "jwt_secret": "semantic-layer-unit-test-secret-32-bytes",
    }
    base.update(overrides)
    return Settings(**base)


class _FakeUserStore:
    def __init__(self, initial: list[UserRecord] | None = None) -> None:
        self.users: dict[str, UserRecord] = {u.username: u for u in (initial or [])}

    async def create_user(
        self,
        *,
        username: str,
        password: str,
        tenant_id: str,
        roles: tuple[str, ...] | list[str] = (),
        org_scopes: tuple[str, ...] | list[str] = (),
        is_active: bool = True,
        if_not_exists: bool = False,
    ) -> UserRecord | None:
        clean = username.strip().lower()
        if clean in self.users:
            if if_not_exists:
                return None
            raise DuplicateUsernameError(f"User '{clean}' already exists")
        now = datetime.now(UTC)
        record = UserRecord(
            id=uuid.uuid4(),
            username=clean,
            password_hash=hash_password(password),
            tenant_id=tenant_id.strip(),
            roles=tuple(roles),
            org_scopes=tuple(org_scopes),
            is_active=is_active,
            must_change_password=True,
            created_at=now,
            updated_at=now,
        )
        self.users[clean] = record
        return record

    async def get_by_id(self, user_id: uuid.UUID) -> UserRecord | None:
        return next((user for user in self.users.values() if user.id == user_id), None)

    async def change_password(
        self, user_id: uuid.UUID, new_password: str, *, expected_version: int
    ) -> UserRecord | None:
        existing = await self.get_by_id(user_id)
        if existing is None or existing.version != expected_version:
            return None
        updated = existing.model_copy(
            update={
                "password_hash": hash_password(new_password),
                "must_change_password": False,
                "auth_version": existing.auth_version + 1,
                "version": existing.version + 1,
                "updated_at": datetime.now(UTC),
            }
        )
        self.users[existing.username] = updated
        return updated

    async def record_login(
        self, user_id: uuid.UUID, *, expected_version: int, expected_auth_version: int
    ) -> bool:
        existing = await self.get_by_id(user_id)
        if (
            existing is None or not existing.is_active
            or existing.version != expected_version
            or existing.auth_version != expected_auth_version
        ):
            return False
        self.users[existing.username] = existing.model_copy(
            update={"last_login_at": datetime.now(UTC)}
        )
        return True

    async def get_by_username(self, username: str) -> UserRecord | None:
        return self.users.get(username.strip().lower())

    async def set_password(self, username: str, new_password: str) -> UserRecord | None:
        existing = self.users.get(username.strip())
        if existing is None:
            return None
        updated = existing.model_copy(
            update={"password_hash": hash_password(new_password), "updated_at": datetime.now(UTC)}
        )
        self.users[existing.username] = updated
        return updated

    async def set_active(self, username: str, *, is_active: bool) -> UserRecord | None:
        existing = self.users.get(username.strip())
        if existing is None:
            return None
        updated = existing.model_copy(
            update={"is_active": is_active, "updated_at": datetime.now(UTC)}
        )
        self.users[existing.username] = updated
        return updated

    async def list_users(self, tenant_id: str | None = None) -> list[UserPublic]:
        items = sorted(self.users.values(), key=lambda item: item.username)
        return [
            item.to_public()
            for item in items
            if tenant_id is None or item.tenant_id == tenant_id
        ]


def test_discover_users_migration_sql() -> None:
    migrations = discover_migrations()
    versions = [m.version for m in migrations]
    assert "002_users" in versions
    users_migration = next(m for m in migrations if m.version == "002_users")
    assert "CREATE TABLE IF NOT EXISTS users" in users_migration.sql
    assert "username" in users_migration.sql
    assert "password_hash" in users_migration.sql
    assert "is_active" in users_migration.sql


def test_password_hashing_and_verification() -> None:
    digest1 = hash_password("correct horse battery staple")
    digest2 = hash_password("correct horse battery staple")
    assert digest1.startswith("scrypt$")
    assert digest1 != digest2
    assert verify_password("correct horse battery staple", digest1) is True
    assert verify_password("wrong-password", digest1) is False
    assert verify_password("", digest1) is False
    assert verify_password("anything", "not-a-valid-hash") is False
    assert verify_password("anything", "scrypt$bad$8$1$aa$bb") is False
    dummy_verify("wrong-password")


def test_bootstrap_admin_settings_validation() -> None:
    empty = _settings(bootstrap_admin_username="   ", bootstrap_admin_password="")
    assert empty.bootstrap_admin_username is None
    assert empty.bootstrap_admin_password is None

    with pytest.raises(ValidationError):
        _settings(bootstrap_admin_username="admin")
    with pytest.raises(ValidationError):
        _settings(bootstrap_admin_password="secret")
    with pytest.raises(ValidationError):
        _settings(
            bootstrap_admin_username="admin",
            bootstrap_admin_password="secret",
            bootstrap_admin_tenant_id="  ",
        )


def test_known_development_bootstrap_password_requires_development_mode() -> None:
    with pytest.raises(ValidationError):
        _settings(
            bootstrap_admin_username="admin",
            bootstrap_admin_password="local-console-change-2026",
        )
    with pytest.raises(ValidationError):
        _settings(
            bootstrap_admin_username="operator",
            bootstrap_admin_password="local-console-change-2026",
        )
    allowed = _settings(
        bootstrap_admin_username="admin",
        bootstrap_admin_password="local-console-change-2026",
        development_mode=True,
    )
    assert allowed.development_mode is True


async def test_ensure_bootstrap_admin_is_idempotent() -> None:
    store = _FakeUserStore()
    disabled_settings = _settings()
    assert await ensure_bootstrap_admin(store, disabled_settings) is None  # type: ignore[arg-type]

    enabled_settings = _settings(
        bootstrap_admin_username="admin",
        bootstrap_admin_password="initial-password",
        bootstrap_admin_tenant_id="acme",
        bootstrap_admin_roles="admin,platform_admin",
    )
    created = await ensure_bootstrap_admin(store, enabled_settings)  # type: ignore[arg-type]
    assert created is not None
    assert created.username == "admin"
    assert created.tenant_id == "acme"
    assert created.roles == ("admin", "platform_admin")
    assert created.must_change_password is True

    # Calling again with a different password must not overwrite existing user credentials.
    changed_settings = _settings(
        bootstrap_admin_username="admin",
        bootstrap_admin_password="new-password",
        bootstrap_admin_tenant_id="acme",
    )
    second = await ensure_bootstrap_admin(store, changed_settings)  # type: ignore[arg-type]
    assert second is None
    stored = await store.get_by_username("admin")
    assert stored is not None
    assert verify_password("initial-password", stored.password_hash) is True


async def test_postgres_user_store_crud_with_fake_db() -> None:
    rows: dict[str, tuple[Any, ...]] = {}

    class _FakeUniqueViolation(Exception):
        pass

    _FakeUniqueViolation.__name__ = "UniqueViolation"

    class _FakeCursor:
        def __init__(self) -> None:
            self._result: tuple[Any, ...] | None = None
            self._results: list[tuple[Any, ...]] = []

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
            normalized = " ".join(sql.split())
            if normalized.startswith("INSERT INTO users"):
                assert params is not None
                uid, username, pw_hash, tenant_id, roles_json, scopes_json, is_active, must_change = params
                now = datetime.now(UTC)
                if username in rows:
                    if "ON CONFLICT (username) DO NOTHING" in normalized:
                        self._result = None
                        return
                    raise _FakeUniqueViolation("duplicate username")
                row = (
                    uid,
                    username,
                    pw_hash,
                    tenant_id,
                    json.loads(roles_json),
                    json.loads(scopes_json),
                    is_active,
                    now,
                    now,
                    must_change,
                    0,
                    1,
                    None,
                )
                rows[username] = row
                self._result = row
                return
            if "FROM users WHERE username = %s" in normalized:
                assert params is not None
                self._result = rows.get(params[0])
                return
            if "SET password_hash = %s" in normalized:
                assert params is not None
                pw_hash, username = params
                old = rows.get(username)
                if old is None:
                    self._result = None
                    return
                updated = (
                    old[0], old[1], pw_hash, old[3], old[4], old[5], old[6], old[7],
                    datetime.now(UTC), True, old[10] + 1, old[11] + 1, old[12],
                )
                rows[username] = updated
                self._result = updated
                return
            if "SET is_active = %s" in normalized:
                assert params is not None
                active, username, _expected = params
                old = rows.get(username)
                if old is None:
                    self._result = None
                    return
                updated = (
                    old[0], old[1], old[2], old[3], old[4], old[5], active, old[7],
                    datetime.now(UTC), old[9], old[10] + 1, old[11] + 1, old[12],
                )
                rows[username] = updated
                self._result = updated
                return
            if "FROM users ORDER BY username ASC" in normalized:
                assert params is None
                self._results = [rows[k] for k in sorted(rows)]
                return
            raise AssertionError(f"Unexpected SQL: {normalized}")

        async def fetchone(self) -> tuple[Any, ...] | None:
            return self._result

        async def fetchall(self) -> list[tuple[Any, ...]]:
            return self._results

    class _FakeConn:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    class _FakePool:
        def connection(self) -> _FakeConn:
            return _FakeConn()

    class _FakeMetaDB:
        pool = _FakePool()

    store = PostgresUserStore(_FakeMetaDB())  # type: ignore[arg-type]
    created = await store.create_user(
        username="alice",
        password="secret-password",
        tenant_id="tenant_a",
        roles=["admin", "admin"],
        org_scopes=["apac"],
    )
    assert created is not None
    assert created.roles == ("admin",)
    assert "password_hash" not in created.model_dump()

    with pytest.raises(DuplicateUsernameError):
        await store.create_user(
            username="alice",
            password="other-password",
            tenant_id="tenant_a",
        )

    assert (
        await store.create_user(
            username="alice",
            password="other-password",
            tenant_id="tenant_a",
            if_not_exists=True,
        )
        is None
    )

    fetched = await store.get_by_username(" alice ")
    assert fetched is not None
    assert verify_password("secret-password", fetched.password_hash)

    rotated = await store.set_password("alice", "rotated-password")
    assert rotated is not None
    assert verify_password("rotated-password", rotated.password_hash)

    disabled = await store.set_active("alice", is_active=False)
    assert disabled is not None and disabled.is_active is False

    users = await store.list_users()
    assert len(users) == 1
    assert users[0].username == "alice"
    assert users[0].is_active is False


def test_login_endpoint_success_and_me_roundtrip() -> None:
    now = datetime.now(UTC)
    store = _FakeUserStore(
        [
            UserRecord(
                id=uuid.uuid4(),
                username="alice",
                password_hash=hash_password("hunter2-strong"),
                tenant_id="acme",
                roles=("admin", "analyst"),
                org_scopes=("apac",),
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        ]
    )
    app = create_app(
        settings=_settings(
            jwt_issuer="semantic-layer",
            jwt_audience="console",
            login_token_ttl_sec=1800,
        )
    )
    app.state.user_store = store
    app.state.login_rate_limiter = InMemoryRateLimiter()

    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": " alice ", "password": "hunter2-strong"},
        headers={"X-Trace-Id": "trace-login-1"},
    )
    assert resp.status_code == 200
    assert resp.headers["X-Trace-Id"] == "trace-login-1"
    payload = resp.json()
    assert payload["token_type"] == "bearer"
    assert payload["expires_in"] == 1800
    assert payload["caller"]["user_id"] == "alice"
    assert payload["caller"]["tenant_id"] == "acme"
    assert payload["caller"]["is_admin"] is True
    assert payload["caller"]["is_platform_admin"] is False

    me_resp = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {payload['access_token']}"},
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["user_id"] == "alice"
    assert me_resp.json()["tenant_id"] == "acme"


def test_account_rate_limit_blocks_before_password_verification_across_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(login_rate_limit_max_attempts=2, login_rate_limit_window_sec=60)
    now = datetime.now(UTC)
    store = _FakeUserStore([
        UserRecord(
            id=uuid.uuid4(), username="alice", password_hash=hash_password("a correct password"),
            tenant_id="acme", roles=("analyst",), is_active=True,
            created_at=now, updated_at=now,
        )
    ])
    app = create_app(settings=settings)
    app.state.user_store = store
    app.state.login_rate_limiter = InMemoryRateLimiter(capacity=2, refill_per_sec=2 / 60.0)
    client = TestClient(app)
    ips = iter(("203.0.113.1", "203.0.113.2", "203.0.113.3"))
    monkeypatch.setattr(auth_router, "_client_ip", lambda _request, _settings: next(ips))
    verify_calls = 0
    original_verify = auth_router.verify_password

    def _counting_verify(password: str, password_hash_value: str) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return original_verify(password, password_hash_value)

    monkeypatch.setattr(auth_router, "verify_password", _counting_verify)

    first = client.post("/api/v1/auth/login", json={"username": "alice", "password": "wrong-one"})
    second = client.post("/api/v1/auth/login", json={"username": "alice", "password": "wrong-two"})
    blocked = client.post("/api/v1/auth/login", json={"username": "alice", "password": "a correct password"})
    assert first.status_code == second.status_code == 401
    assert blocked.status_code == 429
    assert verify_calls == 2


def test_login_endpoint_rejects_bad_credentials_disabled_and_rate_limit() -> None:
    now = datetime.now(UTC)
    store = _FakeUserStore(
        [
            UserRecord(
                id=uuid.uuid4(),
                username="disabled-user",
                password_hash=hash_password("valid-pass"),
                tenant_id="acme",
                roles=("analyst",),
                org_scopes=(),
                is_active=False,
                created_at=now,
                updated_at=now,
            ),
            UserRecord(
                id=uuid.uuid4(),
                username="bob",
                password_hash=hash_password("correct-pass"),
                tenant_id="acme",
                roles=("analyst",),
                org_scopes=(),
                is_active=True,
                created_at=now,
                updated_at=now,
            ),
        ]
    )
    app = create_app(settings=_settings(login_rate_limit_max_attempts=5, login_rate_limit_window_sec=60))
    app.state.user_store = store
    app.state.login_rate_limiter = InMemoryRateLimiter(capacity=5, refill_per_sec=5 / 60.0)
    client = TestClient(app)

    # Unknown user
    r_missing = client.post("/api/v1/auth/login", json={"username": "nobody", "password": "pw"})
    assert r_missing.status_code == 401
    assert r_missing.json()["detail"]["error_code"] == "INVALID_CREDENTIALS"

    # Disabled user with wrong password does NOT reveal disabled status
    r_disabled_wrong = client.post(
        "/api/v1/auth/login", json={"username": "disabled-user", "password": "wrong"}
    )
    assert r_disabled_wrong.status_code == 401

    # Disabled user with valid password gets 403 ACCOUNT_DISABLED
    r_disabled_ok = client.post(
        "/api/v1/auth/login", json={"username": "disabled-user", "password": "valid-pass"}
    )
    assert r_disabled_ok.status_code == 403
    assert r_disabled_ok.json()["detail"]["error_code"] == "ACCOUNT_DISABLED"

    # Per-IP rate limiting remains effective across varying usernames.
    assert client.post("/api/v1/auth/login", json={"username": "bob", "password": "bad"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"username": "bob", "password": "bad"}).status_code == 401
    r_limited = client.post("/api/v1/auth/login", json={"username": "bob", "password": "correct-pass"})
    assert r_limited.status_code == 429
    assert int(r_limited.headers["Retry-After"]) >= 1
    assert r_limited.json()["detail"]["error_code"] == "RATE_LIMITED"


def test_login_endpoint_returns_503_without_hs256_secret() -> None:
    app = create_app(
        settings=_settings(
            jwt_secret=None,
            jwt_public_key="-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n-----END PUBLIC KEY-----",
            jwt_algorithms=("RS256",),
        )
    )
    app.state.user_store = _FakeUserStore()
    app.state.login_rate_limiter = InMemoryRateLimiter()
    client = TestClient(app)

    resp = client.post("/api/v1/auth/login", json={"username": "admin", "password": "pw"})
    assert resp.status_code == 503
    assert resp.json()["detail"]["error_code"] == "LOGIN_UNAVAILABLE"


def test_cli_user_management_commands_use_admin_api(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[tuple[str, str, Any]] = []

    def _handler(request: Any) -> Any:
        body = json.loads(request.content.decode()) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.method == "POST":
            return httpx.Response(201, json={
                "id": "00000000-0000-0000-0000-000000000001",
                "username": "alice", "tenant_id": "acme", "roles": ["analyst"],
                "org_scopes": [], "is_active": True, "must_change_password": True,
                "auth_version": 0, "version": 1, "last_login_at": None,
                "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
            })
        return httpx.Response(200, json={"items": [], "total": 0, "limit": 25, "offset": 0})

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        semanticctl,
        "http_client_factory",
        lambda base_url, headers: httpx.Client(base_url=base_url, headers=headers, transport=transport),
    )
    runner = CliRunner()
    common = ["--server-url", "http://localhost:8000", "--token", "signed-token"]
    created = runner.invoke(
        semanticctl.app,
        ["user", "create", "Alice", "--tenant-id", "acme", "--password", "a strong initial password", *common],
    )
    assert created.exit_code == 0, created.output
    assert json.loads(created.stdout)["username"] == "alice"

    listed = runner.invoke(semanticctl.app, ["user", "list", *common])
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.stdout)["total"] == 0
    assert requests == [
        ("POST", "/api/v1/admin/users", {
            "username": "Alice", "password": "a strong initial password",
            "roles": ["analyst"], "org_scopes": [], "tenant_id": "acme",
        }),
        ("GET", "/api/v1/admin/users", None),
    ]


def test_cli_user_management_requires_api_token() -> None:
    result = CliRunner().invoke(semanticctl.app, ["user", "list"])
    assert result.exit_code == 1
    assert "require --server-url and --token" in result.stderr
