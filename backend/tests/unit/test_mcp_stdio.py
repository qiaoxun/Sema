import json
import time
from typing import Any

import httpx
import jwt
import pytest

from semantic_layer.mcp_stdio import (
    StdioConfig,
    build_local_caller_context,
    create_stdio_mcp_server,
    load_stdio_config,
)


def test_proxy_mode_prefers_jwt_and_falls_back_to_pinned_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_SERVER_URL", raising=False)
    monkeypatch.delenv("SL_STDIO_AUTH_JWT", raising=False)
    monkeypatch.setenv("SL_STDIO_TENANT_ID", "t_acme")
    monkeypatch.setenv("SL_STDIO_USER_ID", "u_dev")
    cfg = load_stdio_config(mode="proxy")
    assert cfg.mode == "local"
    assert cfg.tenant_id == "t_acme"

    monkeypatch.setenv("SL_SERVER_URL", "https://sl.internal/")
    monkeypatch.setenv("SL_STDIO_AUTH_JWT", "jwt-token-123")
    cfg = load_stdio_config(mode="proxy")
    assert cfg.mode == "proxy"
    assert cfg.server_url == "https://sl.internal"
    assert cfg.auth_token == "jwt-token-123"


def test_local_mode_accepts_jwt_without_pinned_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SL_STDIO_AUTH_JWT", "jwt-token-123")
    monkeypatch.delenv("SL_STDIO_TENANT_ID", raising=False)
    monkeypatch.delenv("SL_STDIO_USER_ID", raising=False)
    cfg = load_stdio_config(mode="local")
    assert cfg.mode == "local"
    assert cfg.auth_token == "jwt-token-123"


def test_proxy_requires_https_unless_explicit_local_dev_setting() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        create_stdio_mcp_server(
            StdioConfig(mode="proxy", server_url="http://sl.internal", auth_token="jwt")
        )
    create_stdio_mcp_server(
        StdioConfig(
            mode="proxy",
            server_url="http://sl.internal",
            auth_token="jwt",
            allow_insecure_http=True,
        )
    )
def test_jwt_only_local_context_does_not_require_application_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SL_META_DB_DSN", raising=False)
    monkeypatch.delenv("SL_MASTER_KEY", raising=False)
    monkeypatch.setenv("SL_JWT_SECRET", "s" * 32)
    token = jwt.encode(
        {"tenant_id": "t_jwt", "sub": "u_jwt", "exp": int(time.time()) + 60},
        "s" * 32,
        algorithm="HS256",
    )

    context = build_local_caller_context(StdioConfig(mode="local", auth_token=token))

    assert context.tenant_id == "t_jwt"
    assert context.user_id == "u_jwt"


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
    content, structured_content = await mcp.call_tool(
        "execute_semantic_query", {"dsl": query_dsl}
    )

    assert structured_content == {"ok": True, "rows": [{"gmv": 42}]}
    assert len(content) == 1
    assert captured_requests == [
        (
            "POST",
            "/api/v1/agent/tools/execute_semantic_query",
            "Bearer jwt-token-123",
            {"dsl": query_dsl},
        )
    ]

    exploratory_dsl = {"domain": "sales", "root_entity": "orders"}
    _, exploratory_structured_content = await mcp.call_tool(
        "execute_exploratory_query", {"dsl": exploratory_dsl}
    )
    assert exploratory_structured_content == {"ok": True, "rows": [{"gmv": 42}]}
    assert captured_requests[-1] == (
        "POST",
        "/api/v1/agent/tools/execute_exploratory_query",
        "Bearer jwt-token-123",
        exploratory_dsl,
    )

    _, search_structured_content = await mcp.call_tool(
        "search_semantic_assets",
        {"query": "revenue", "domain": "finance", "top_k": 3},
    )
    assert search_structured_content == {"ok": True, "rows": [{"gmv": 42}]}
    assert len(captured_requests) == 3
    assert captured_requests[2] == (
        "POST",
        "/api/v1/agent/tools/search_semantic_assets",
        "Bearer jwt-token-123",
        {"query": "revenue", "domain": "finance", "top_k": 3},
    )


def test_local_stdio_propagates_pinned_context_with_derived_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Any] = []

    monkeypatch.delenv("SL_META_DB_DSN", raising=False)
    monkeypatch.delenv("SL_MASTER_KEY", raising=False)
    monkeypatch.setenv("SL_UNBOUNDED_SCAN_ROLES", "scan_admin")
    monkeypatch.setenv("SL_HIDE_SQL_ROLES", "sql_hidden")
    monkeypatch.setattr(
        "semantic_layer.mcp_stdio.create_mcp_server",
        lambda caller_context=None: captured.append(caller_context) or object(),
    )
    config = StdioConfig(
        mode="local",
        tenant_id="tenant-a",
        user_id="user-a",
        roles=("scan_admin", "sql_hidden"),
    )

    create_stdio_mcp_server(config)

    assert len(captured) == 1
    context = captured[0]
    assert context.tenant_id == "tenant-a"
    assert context.user_id == "user-a"
    assert context.allow_unbounded_partition_scan is True
    assert context.can_view_compiled_sql is False
