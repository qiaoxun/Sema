import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import jwt
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

import semantic_layer.main as main_module
from semantic_layer.api.mcp_server import (
    SqlRedactionMiddleware,
    _AuthContextMiddleware,
    create_mcp_http_app,
    create_mcp_server,
)
from semantic_layer.auth.context import (
    CallerContext,
    get_current_caller,
    require_authenticated,
    reset_current_caller,
    set_current_caller,
)
from semantic_layer.config import Settings
from semantic_layer.main import _McpRootPathAdapter

EXPECTED_PRD_TOOLS = {
    "search_semantic_assets",
    "get_model_details",
    "lookup_dimension_values",
    "execute_semantic_query",
    "execute_exploratory_query",
    "explain_query_lineage",
}

FORBIDDEN_AUTH_PARAMS = {"tenant_id", "user_id", "roles", "org_scopes"}


def _auth_settings() -> Settings:
    return Settings(
        meta_db_dsn="postgresql://test",
        master_key="0123456789abcdef0123456789abcdef",
        jwt_secret="s" * 32,
        mcp_allowed_hosts=["test", "test:*"],
        hide_sql_roles=("restricted",),
    )


def _auth_header(roles: list[str] | None = None) -> dict[str, str]:
    claims: dict[str, object] = {
        "tenant_id": "tenant-1",
        "sub": "user-1",
        "exp": int(time.time()) + 300,
    }
    if roles:
        claims["roles"] = roles
    token = jwt.encode(claims, "s" * 32, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_authenticated_mcp_tool_preserves_http_request_context() -> None:
    async def protected_tool(scope: object, receive: object, send: object) -> None:
        context = require_authenticated()
        await send({"type": "http.response.start", "status": 200, "headers": []})  # type: ignore[misc]
        await send(
            {
                "type": "http.response.body",
                "body": context.tenant_id.encode("utf-8"),
            }
        )  # type: ignore[misc]

    app = FastAPI()
    app.mount("/mcp", _AuthContextMiddleware(protected_tool, _auth_settings()))

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/mcp/", headers=_auth_header())

    assert response.status_code == 200
    assert response.text == "tenant-1"
    assert get_current_caller() is None


@pytest.mark.asyncio
async def test_mcp_server_registers_five_prd_tools() -> None:
    mcp = create_mcp_server()
    tools = await mcp.list_tools()
    tool_names = {tool.name for tool in tools}
    assert EXPECTED_PRD_TOOLS.issubset(tool_names)

    for tool in tools:
        properties = tool.inputSchema.get("properties", {})
        assert FORBIDDEN_AUTH_PARAMS.isdisjoint(properties.keys()), (
            f"Tool {tool.name} leaked auth parameter(s): {FORBIDDEN_AUTH_PARAMS & set(properties)}"
        )


@pytest.mark.asyncio
async def test_mcp_http_without_settings_rejects_unauthenticated_request() -> None:
    mcp = create_mcp_server()
    mcp_app = create_mcp_http_app(mcp, stateless_http=True)
    test_app = FastAPI()
    test_app.mount("/mcp", mcp_app)

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_mcp_http_with_valid_auth_accepts_request() -> None:
    mcp = create_mcp_server()
    mcp_app = create_mcp_http_app(mcp, stateless_http=True, settings=_auth_settings())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    test_app = FastAPI(lifespan=lifespan)
    test_app.mount("/mcp", mcp_app)

    async with (
        lifespan(test_app),
        AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://test",
            follow_redirects=True,
        ) as client,
    ):
        response = await client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                **_auth_header(),
            },
        )

    assert response.status_code == 200
    for tool_name in EXPECTED_PRD_TOOLS:
        assert tool_name in response.text


@pytest.mark.asyncio
async def test_mounted_mcp_paths_redact_sql_for_restricted_callers() -> None:
    mcp = create_mcp_server()

    @mcp.tool()
    async def leak_sql() -> dict[str, str]:
        return {
            "sql": "UPDATE secret SET value = 1",
            "lineage_sql": "SELECT value FROM secret",
        }

    mcp_app = create_mcp_http_app(mcp, stateless_http=True, settings=_auth_settings())
    test_app = FastAPI()
    test_app.add_route("/mcp", _McpRootPathAdapter(mcp_app), methods=["POST"])
    test_app.mount("/mcp", mcp_app)

    async with mcp.session_manager.run(), AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        headers = {"Accept": "application/json, text/event-stream", **_auth_header(["restricted"])}
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "leak_sql", "arguments": {}},
        }
        root_response = await client.post("/mcp", json=payload, headers=headers)
        mounted_response = await client.post("/mcp/", json=payload, headers=headers)

    assert root_response.status_code == mounted_response.status_code == 200
    assert root_response.text.count("[redacted]") == 3
    assert mounted_response.text.count("[redacted]") == 3
    assert "UPDATE secret" not in root_response.text
    assert "SELECT value" not in mounted_response.text


@pytest.mark.asyncio
async def test_unauthenticated_rest_response_redacts_sql() -> None:
    settings = _auth_settings()
    test_app = FastAPI()
    test_app.add_middleware(SqlRedactionMiddleware, settings=settings, rest_only=True)

    @test_app.get("/api/result")
    async def result() -> JSONResponse:
        return JSONResponse(
            {
                "sql": "SELECT secret FROM credentials",
                "detail": "backend failed: INSERT INTO credentials VALUES (1)",
                "message": "SELECT secret FROM credentials",
            }
        )

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.get("/api/result")

    assert response.status_code == 200
    assert response.json() == {
        "sql": "[redacted]",
        "detail": "[redacted]",
        "message": "[redacted]",
    }
    assert "SELECT secret" not in response.text


@pytest.mark.asyncio
async def test_sse_redaction_buffers_split_events() -> None:
    sent: list[dict[str, object]] = []
    event = b'data: {"sql":"SELECT secret FROM credentials"}\n\n'
    split = len(event) // 2

    async def app(scope: object, receive: object, send: object) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": event[:split], "more_body": True})
        await send({"type": "http.response.body", "body": event[split:]})

    context = CallerContext(
        tenant_id="tenant", user_id="user", can_view_compiled_sql=False, trace_id="trace"
    )
    token = set_current_caller(context)
    try:
        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        await SqlRedactionMiddleware(app)(
            {"type": "http", "path": "/api/events", "headers": []}, lambda: None, send
        )
    finally:
        reset_current_caller(token)

    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    assert b"SELECT secret" not in body
    assert b"[redacted]" in body
    assert body.endswith(b"\n\n")


@pytest.mark.asyncio
async def test_rest_redaction_middleware_masks_sql_for_hidden_role() -> None:
    settings = _auth_settings()
    test_app = FastAPI()
    test_app.add_middleware(SqlRedactionMiddleware, settings=settings, rest_only=True)

    @test_app.get("/api/result")
    async def result() -> JSONResponse:
        return JSONResponse(
            {
                "sql": "DELETE FROM secret",
                "lineage_sql": "WITH x AS (SELECT 1) SELECT * FROM x",
                "detail": "backend failed: INSERT INTO secret VALUES (1)",
                "rows": [{"value": 1}],
            }
        )

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.get("/api/result", headers=_auth_header(["restricted"]))
        authorized_response = await client.get("/api/result", headers=_auth_header())

    assert response.status_code == authorized_response.status_code == 200
    assert response.json() == {
        "sql": "[redacted]",
        "lineage_sql": "[redacted]",
        "detail": "[redacted]",
        "rows": [{"value": 1}],
    }
    assert authorized_response.json()["sql"] == "DELETE FROM secret"


@pytest.mark.asyncio
async def test_mcp_http_rejects_untrusted_host_header() -> None:
    mcp = create_mcp_server()
    mcp_app = create_mcp_http_app(mcp, stateless_http=True, settings=_auth_settings())
    test_app = FastAPI()
    test_app.mount("/mcp", mcp_app)

    async with mcp.session_manager.run(), AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                "Host": "attacker.example",
                **_auth_header(),
            },
        )

    assert response.status_code == 421


def test_default_app_loads_mcp_transport_security_from_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text(
        'SL_MCP_ALLOWED_HOSTS=["trusted.example"]\n'
        'SL_MCP_ALLOWED_ORIGINS=["https://trusted.example"]\n'
        "SL_MCP_STATELESS_HTTP=false\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SL_MCP_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("SL_MCP_ALLOWED_ORIGINS", raising=False)

    captured: dict[str, object] = {}

    def capture_mcp_server(*args: object, **kwargs: object) -> object:
        mcp = create_mcp_server(*args, **kwargs)
        captured["mcp"] = mcp
        return mcp

    monkeypatch.setattr(main_module, "create_mcp_server", capture_mcp_server)
    main_module.create_app()

    security = captured["mcp"].settings.transport_security  # type: ignore[union-attr]
    assert security.allowed_hosts == ["trusted.example"]
    assert security.allowed_origins == ["https://trusted.example"]
    assert captured["mcp"].settings.stateless_http is False  # type: ignore[union-attr]


def test_default_app_loads_mcp_stateless_http_from_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("SL_MCP_STATELESS_HTTP=false\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SL_MCP_STATELESS_HTTP", "true")

    mcp = create_mcp_server()

    assert mcp.settings.stateless_http is True


def test_explicit_settings_control_mcp_stateless_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SL_MCP_STATELESS_HTTP", "true")
    settings = _auth_settings().model_copy(update={"mcp_stateless_http": False})
    captured: dict[str, object] = {}
    original_create_mcp_server = main_module.create_mcp_server

    def capture_mcp_server(*args: object, **kwargs: object) -> object:
        mcp = original_create_mcp_server(*args, **kwargs)
        captured["mcp"] = mcp
        return mcp

    monkeypatch.setattr(main_module, "create_mcp_server", capture_mcp_server)
    main_module.create_app(settings=settings)

    assert captured["mcp"].settings.stateless_http is False  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_main_app_mounts_stateless_mcp_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubDB:
        def __init__(self, **_: object) -> None:
            pass

        async def open(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class StubCache:
        def __init__(self, **_: object) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://sl:sl@localhost:5432/sl_meta")
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    monkeypatch.setenv("SL_JWT_SECRET", "s" * 32)
    monkeypatch.setenv("SL_MCP_ALLOWED_HOSTS", '["test", "test:*"]')
    monkeypatch.setattr(main_module, "MetadataDB", StubDB)
    monkeypatch.setattr(main_module, "DomainIRCache", StubCache)

    app = main_module.create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        response = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                **_auth_header(),
            },
        )

        slash_response = await client.post(
            "/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                **_auth_header(),
            },
        )

    assert response.status_code == 200
    assert slash_response.status_code == 200
    for tool_name in EXPECTED_PRD_TOOLS:
        assert tool_name in response.text


@pytest.mark.asyncio
async def test_main_app_default_lifespan_rejects_unauthenticated_mcp_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubDB:
        def __init__(self, **_: object) -> None:
            pass

        async def open(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class StubCache:
        def __init__(self, **_: object) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://sl:sl@localhost:5432/sl_meta")
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    monkeypatch.setenv("SL_JWT_SECRET", "s" * 32)
    monkeypatch.setattr(main_module, "MetadataDB", StubDB)
    monkeypatch.setattr(main_module, "DomainIRCache", StubCache)

    app = main_module.create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        response = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )

    assert response.status_code == 401
