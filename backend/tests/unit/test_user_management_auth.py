from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Self

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from semantic_layer.api.auth_router import _client_ip
from semantic_layer.auth.context import issue_access_token
from semantic_layer.auth.passwords import hash_password
from semantic_layer.config import Settings
from semantic_layer.main import create_app
from semantic_layer.retrieval.rate_limiter import RateLimitExceeded
from semantic_layer.storage.login_rate_limiter import PostgresLoginRateLimiter
from semantic_layer.storage.users import UserRecord


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "meta_db_dsn": "postgresql://semantic:semantic@localhost:5432/semantic_layer",
        "master_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "jwt_secret": "user-management-auth-test-secret-32-bytes",
    }
    values.update(overrides)
    return Settings(**values)


def test_external_jwt_does_not_require_local_user_store() -> None:
    settings = _settings()
    app = create_app(settings=settings)
    token, _ = issue_access_token(
        tenant_id="tenant-a", user_id="gateway-user", roles=("analyst",), settings=settings,
    )
    response = TestClient(app).get(
        "/api/v1/agent/ping", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200


def test_local_jwt_fails_closed_when_account_store_is_unavailable() -> None:
    settings = _settings()
    app = create_app(settings=settings)
    token, _ = issue_access_token(
        tenant_id="tenant-a", user_id="alice", roles=("analyst",), settings=settings,
        local_user_id=uuid.uuid4(), auth_version=0,
    )
    response = TestClient(app).get(
        "/api/v1/agent/ping", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 503
    assert response.json()["detail"]["error_code"] == "AUTH_STORE_UNAVAILABLE"


def test_stale_or_disabled_local_account_is_rejected() -> None:
    settings = _settings()
    app = create_app(settings=settings)
    user_id = uuid.uuid4()
    token, _ = issue_access_token(
        tenant_id="tenant-a", user_id="alice", roles=("analyst",), settings=settings,
        local_user_id=user_id, auth_version=2,
    )

    class _Store:
        async def get_by_id(self, requested_id: uuid.UUID) -> UserRecord | None:
            return UserRecord(
                id=requested_id, username="alice", password_hash=hash_password("a local password 2026"),
                tenant_id="tenant-a", roles=("analyst",), is_active=False, auth_version=2,
                created_at=datetime.now(UTC), updated_at=datetime.now(UTC),
            )

    app.state.user_store = _Store()
    response = TestClient(app).get(
        "/api/v1/agent/ping", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 401
    assert response.json()["detail"]["error_code"] == "LOCAL_SESSION_REVOKED"


def test_password_login_fails_closed_without_a_shared_limiter() -> None:
    settings = _settings()
    app = create_app(settings=settings)
    app.state.user_store = object()
    response = TestClient(app).post(
        "/api/v1/auth/login",
        json={"username": "alice", "password": "a valid password 2026"},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["error_code"] == "LOGIN_RATE_LIMITER_UNAVAILABLE"


def test_login_rate_limit_ignores_untrusted_forwarding_headers() -> None:
    settings = _settings()
    request = Request({
        "type": "http", "method": "POST", "path": "/api/v1/auth/login",
        "headers": [(b"x-real-ip", b"203.0.113.40")],
        "client": ("198.51.100.10", 8000),
    })
    assert _client_ip(request, settings) == "198.51.100.10"


def test_login_rate_limit_uses_forwarded_client_behind_configured_proxy() -> None:
    settings = _settings(trusted_proxy_ips="10.0.0.0/8")
    request = Request({
        "type": "http", "method": "POST", "path": "/api/v1/auth/login",
        "headers": [(b"x-forwarded-for", b"203.0.113.40, 10.2.3.4")],
        "client": ("10.1.2.3", 8000),
    })
    assert _client_ip(request, settings) == "203.0.113.40"


class _RateCursor:
    def __init__(self, db: _RateDB) -> None:
        self.db = db
        self.row: tuple[float] | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: str, params: tuple[Any, ...]) -> None:
        if query.startswith("INSERT INTO login_rate_limits"):
            key, capacity, _capacity, _refill = params
            self.db.buckets.setdefault(key, float(capacity))
            self.row = (self.db.buckets[key],)
        elif query.startswith("UPDATE login_rate_limits SET tokens"):
            tokens, key = params
            self.db.buckets[key] = float(tokens)
        elif query.startswith("DELETE FROM login_rate_limits"):
            return
        else:
            raise AssertionError(query)

    async def fetchone(self) -> tuple[float] | None:
        return self.row


class _RateConnection:
    def __init__(self, db: _RateDB) -> None:
        self.db = db

    def cursor(self) -> _RateCursor:
        return _RateCursor(self.db)

    @asynccontextmanager
    async def transaction(self):
        yield self


class _RatePool:
    def __init__(self, db: _RateDB) -> None:
        self.db = db

    @asynccontextmanager
    async def connection(self):
        yield _RateConnection(self.db)


class _RateDB:
    def __init__(self) -> None:
        self.buckets: dict[str, float] = {}
        self.pool = _RatePool(self)


@pytest.mark.asyncio
async def test_login_rate_limit_bucket_is_shared_and_does_not_store_client_ip() -> None:
    db = _RateDB()
    first_worker = PostgresLoginRateLimiter(
        db, capacity=1, refill_per_sec=1 / 60, key="shared-key"
    )  # type: ignore[arg-type]
    second_worker = PostgresLoginRateLimiter(
        db, capacity=1, refill_per_sec=1 / 60, key="shared-key"
    )  # type: ignore[arg-type]
    await first_worker.consume("login-ip:203.0.113.40")
    with pytest.raises(RateLimitExceeded):
        await second_worker.consume("login-ip:203.0.113.40")
    assert len(db.buckets) == 1
    assert "203.0.113.40" not in next(iter(db.buckets))
