import json
from typing import Any

import httpx
import pytest

from semantic_layer.mcp_stdio import (
    StdioConfig,
    create_stdio_mcp_server,
    load_stdio_config,
)


def test_proxy_mode_requires_server_url_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_SERVER_URL", raising=False)
    monkeypatch.delenv("SL_AUTH_TOKEN", raising=False)
    with pytest.raises(ValueError, match="SL_SERVER_URL"):
        load_stdio_config(mode="proxy")

    monkeypatch.setenv("SL_SERVER_URL", "https://sl.internal/")
    with pytest.raises(ValueError, match="SL_AUTH_TOKEN"):
        load_stdio_config(mode="proxy")

    monkeypatch.setenv("SL_AUTH_TOKEN", "jwt-token-123")
    cfg = load_stdio_config(mode="proxy")
    assert isinstance(cfg, StdioConfig)
    assert cfg.mode == "proxy"
    assert cfg.server_url == "https://sl.internal"
    assert cfg.auth_token == "jwt-token-123"


def test_local_mode_requires_pinned_tenant_and_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_STDIO_TENANT_ID", raising=False)
    monkeypatch.delenv("SL_STDIO_USER_ID", raising=False)
    monkeypatch.delenv("SL_STDIO_ROLES", raising=False)
    monkeypatch.delenv("SL_STDIO_ORG_SCOPES", raising=False)

    with pytest.raises(ValueError, match="SL_STDIO_TENANT_ID"):
        load_stdio_config(mode="local")

    monkeypatch.setenv("SL_STDIO_TENANT_ID", "t_acme")
    with pytest.raises(ValueError, match="SL_STDIO_USER_ID"):
        load_stdio_config(mode="local")

    monkeypatch.setenv("SL_STDIO_USER_ID", "u_dev")
    cfg_defaults = load_stdio_config(mode="local")
    assert cfg_defaults.mode == "local"
    assert cfg_defaults.tenant_id == "t_acme"
    assert cfg_defaults.user_id == "u_dev"
    assert cfg_defaults.roles == ()
    assert cfg_defaults.org_scopes == ()

    monkeypatch.setenv("SL_STDIO_ROLES", "analyst, admin , ")
    monkeypatch.setenv("SL_STDIO_ORG_SCOPES", "org_cn,org_us")
    cfg = load_stdio_config(mode="local")
    assert cfg.roles == ("analyst", "admin")
    assert cfg.org_scopes == ("org_cn", "org_us")


@pytest.mark.asyncio
async def test_proxy_mcp_server_forwards_tool_call_with_bearer_auth() -> None:
    captured_requests: list[tuple[str, str, str | None, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(
            (
                request.method,
                request.url.path,
                request.headers.get("Authorization"),
                body,
            )
        )
        return httpx.Response(200, json={"ok": True, "rows": [{"gmv": 42}]})

    cfg = StdioConfig(
        mode="proxy",
        server_url="https://sl.internal",
        auth_token="jwt-token-123",
    )
    mcp = create_stdio_mcp_server(cfg, transport=httpx.MockTransport(handler))

    query_dsl = {"metrics": ["gmv"], "dimensions": ["region"]}
    result = await mcp.call_tool("execute_semantic_query", {"dsl": query_dsl})

    assert result.is_error is False
    assert result.structured_content == {"ok": True, "rows": [{"gmv": 42}]}
    assert captured_requests == [
        (
            "POST",
            "/api/v1/agent/tools/execute_semantic_query",
            "Bearer jwt-token-123",
            {"dsl": query_dsl},
        )
    ]

    search_result = await mcp.call_tool(
        "search_semantic_assets",
        {"query": "revenue", "domain": "finance", "top_k": 3},
    )
    assert search_result.is_error is False
    assert len(captured_requests) == 2
    assert captured_requests[1] == (
        "POST",
        "/api/v1/agent/tools/search_semantic_assets",
        "Bearer jwt-token-123",
        {"query": "revenue", "domain": "finance", "top_k": 3},
    )
