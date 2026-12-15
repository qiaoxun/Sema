from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import semantic_layer.main as main_module
from semantic_layer.api.mcp_server import create_mcp_http_app, create_mcp_server

EXPECTED_PRD_TOOLS = {
    "search_semantic_assets",
    "get_model_details",
    "lookup_dimension_values",
    "execute_semantic_query",
    "explain_query_lineage",
}

FORBIDDEN_AUTH_PARAMS = {"tenant_id", "user_id", "roles", "org_scopes"}


@pytest.mark.asyncio
async def test_mcp_server_registers_five_prd_tools() -> None:
    mcp = create_mcp_server()
    tools = await mcp.list_tools()
    tool_names = {tool.name for tool in tools}
    assert EXPECTED_PRD_TOOLS.issubset(tool_names)

    for tool in tools:
        properties = tool.input_schema.get("properties", {})
        assert FORBIDDEN_AUTH_PARAMS.isdisjoint(properties.keys()), (
            f"Tool {tool.name} leaked auth parameter(s): {FORBIDDEN_AUTH_PARAMS & set(properties)}"
        )


@pytest.mark.asyncio
async def test_mcp_stateless_http_endpoint_responds_to_tools_list() -> None:
    mcp = create_mcp_server()
    mcp_app = create_mcp_http_app(mcp, stateless_http=True)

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
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )

    assert response.status_code == 200
    for tool_name in EXPECTED_PRD_TOOLS:
        assert tool_name in response.text


@pytest.mark.asyncio
async def test_main_app_mounts_stateless_mcp_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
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
            headers={"Accept": "application/json, text/event-stream"},
        )

    assert response.status_code == 200
    for tool_name in EXPECTED_PRD_TOOLS:
        assert tool_name in response.text
