from datetime import UTC, datetime, timedelta
from typing import Annotated

import jwt
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from semantic_layer.api.admin_router import router as admin_router
from semantic_layer.api.agent_router import router as agent_router
from semantic_layer.auth.context import (
    CallerContext,
    get_current_caller,
    require_caller_context,
)
from semantic_layer.config import Settings

JWT_SECRET = "r" * 32


def _settings() -> Settings:
    return Settings(
        meta_db_dsn="postgresql://unused",
        master_key="m" * 32,
        jwt_secret=JWT_SECRET,
    )


def _client(*, configure_settings: bool = True) -> TestClient:
    app = FastAPI()
    if configure_settings:
        app.state.settings = _settings()
    app.include_router(agent_router)
    app.include_router(admin_router)

    @app.get("/api/v1/downstream")
    async def downstream(
        _: Annotated[CallerContext, Depends(require_caller_context)],
    ) -> dict[str, str | None]:
        caller = get_current_caller()
        return {
            "tenant_id": caller.tenant_id if caller is not None else None,
            "user_id": caller.user_id if caller is not None else None,
        }

    return TestClient(app)


def _token() -> str:
    return jwt.encode(
        {
            "tenant_id": "tenant-1",
            "sub": "user-1",
            "roles": ["analyst"],
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        JWT_SECRET,
        algorithm="HS256",
    )


def test_rest_routes_require_authentication() -> None:
    client = _client()

    for path in ("/api/v1/agent/ping", "/api/v1/admin/ping"):
        response = client.get(path)
        assert response.status_code == 401


def test_rest_request_without_lifespan_settings_returns_401() -> None:
    client = _client(configure_settings=False)

    response = client.get("/api/v1/downstream")

    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required"}


def test_verified_rest_caller_is_available_to_downstream_services() -> None:
    client = _client()
    headers = {"Authorization": f"Bearer {_token()}"}

    response = client.get("/api/v1/downstream", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"tenant_id": "tenant-1", "user_id": "user-1"}
    assert get_current_caller() is None


def test_agent_and_admin_ping_accept_valid_bearer_token() -> None:
    client = _client()
    headers = {"Authorization": f"Bearer {_token()}"}

    assert client.get("/api/v1/agent/ping", headers=headers).json() == {
        "status": "ok",
        "scope": "agent",
    }
    assert client.get("/api/v1/admin/ping", headers=headers).json() == {
        "status": "ok",
        "scope": "admin",
    }
