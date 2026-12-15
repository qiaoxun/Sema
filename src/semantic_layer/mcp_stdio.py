import argparse
import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer

from semantic_layer.api.mcp_server import create_mcp_server

StdioMode = Literal["proxy", "local"]


@dataclass(frozen=True, slots=True)
class StdioConfig:
    """Validated startup configuration for the dual-mode stdio MCP entrypoint."""

    mode: StdioMode
    server_url: str | None = None
    auth_token: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CallerContext:
    """Process-pinned caller identity bound at startup in local stdio mode."""

    tenant_id: str
    user_id: str
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()


def _parse_csv_env(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _require_env(name: str, mode: StdioMode) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} environment variable is required in {mode} mode")
    return value


def load_stdio_config(mode: StdioMode = "proxy") -> StdioConfig:
    """Load and validate stdio MCP configuration from process environment variables."""
    if mode == "proxy":
        server_url = _require_env("SL_SERVER_URL", mode).rstrip("/")
        auth_token = _require_env("SL_AUTH_TOKEN", mode)
        return StdioConfig(mode="proxy", server_url=server_url, auth_token=auth_token)

    if mode == "local":
        tenant_id = _require_env("SL_STDIO_TENANT_ID", mode)
        user_id = _require_env("SL_STDIO_USER_ID", mode)
        roles = _parse_csv_env(os.getenv("SL_STDIO_ROLES"))
        org_scopes = _parse_csv_env(os.getenv("SL_STDIO_ORG_SCOPES"))
        return StdioConfig(
            mode="local",
            tenant_id=tenant_id,
            user_id=user_id,
            roles=roles,
            org_scopes=org_scopes,
        )

    raise ValueError(f"Unsupported stdio mode: {mode}")


def build_local_caller_context(config: StdioConfig) -> CallerContext:
    """Build the immutable process-pinned CallerContext for local stdio mode."""
    if not config.tenant_id or not config.user_id:
        raise ValueError("Local stdio mode requires tenant_id and user_id")
    return CallerContext(
        tenant_id=config.tenant_id,
        user_id=config.user_id,
        roles=config.roles,
        org_scopes=config.org_scopes,
    )


async def _forward_tool_call(
    config: StdioConfig,
    tool_name: str,
    arguments: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    if not config.server_url or not config.auth_token:
        raise ValueError("Proxy stdio mode requires server_url and auth_token")

    url = f"{config.server_url.rstrip('/')}/api/v1/agent/tools/{tool_name}"
    headers = {"Authorization": f"Bearer {config.auth_token}"}
    payload = {key: value for key, value in arguments.items() if value is not None}

    async with httpx.AsyncClient(transport=transport, timeout=30.0) as client:
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        body = response.json()

    if not isinstance(body, dict):
        raise TypeError(f"Expected JSON object from {url}, got {type(body).__name__}")
    return body


def create_proxy_mcp_server(
    config: StdioConfig,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    """Create a proxy MCP server forwarding the five PRD tools over HTTPS with Bearer auth."""
    if not config.server_url or not config.auth_token:
        raise ValueError("Proxy stdio mode requires server_url and auth_token")

    mcp = MCPServer("semantic-layer")

    @mcp.tool()
    async def search_semantic_assets(
        query: str,
        domain: str | None = None,
        asset_types: list[str] | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Hybrid vector + BM25 search over semantic entities, metrics, glossary, and verified queries."""
        return await _forward_tool_call(
            config,
            "search_semantic_assets",
            {
                "query": query,
                "domain": domain,
                "asset_types": asset_types,
                "top_k": top_k,
            },
            transport=transport,
        )

    @mcp.tool()
    async def get_model_details(
        entity_names: list[str] | None = None,
        metric_names: list[str] | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve detailed entity dimensions, role-qualified relationships, metrics, and caveats."""
        return await _forward_tool_call(
            config,
            "get_model_details",
            {
                "entity_names": entity_names,
                "metric_names": metric_names,
                "domain": domain,
            },
            transport=transport,
        )

    @mcp.tool()
    async def lookup_dimension_values(
        entity: str,
        dimension: str,
        keyword: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Resolve spoken dimension aliases to physical warehouse codes."""
        return await _forward_tool_call(
            config,
            "lookup_dimension_values",
            {
                "entity": entity,
                "dimension": dimension,
                "keyword": keyword,
                "limit": limit,
            },
            transport=transport,
        )

    @mcp.tool()
    async def execute_semantic_query(dsl: dict[str, Any]) -> dict[str, Any]:
        """Compile and execute a deterministic Semantic Query DSL request."""
        return await _forward_tool_call(
            config,
            "execute_semantic_query",
            {"dsl": dsl},
            transport=transport,
        )

    @mcp.tool()
    async def explain_query_lineage(query_id: str) -> dict[str, Any]:
        """Return physical tables, formulas, applied filters, and SQL for a past query_id (P1)."""
        return await _forward_tool_call(
            config,
            "explain_query_lineage",
            {"query_id": query_id},
            transport=transport,
        )

    return mcp


def create_stdio_mcp_server(
    config: StdioConfig,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    """Create the MCP server configured for either remote HTTPS proxy or local dev mode."""
    if config.mode == "proxy":
        return create_proxy_mcp_server(config, transport=transport)

    if config.mode == "local":
        _ = build_local_caller_context(config)
        return create_mcp_server()

    raise ValueError(f"Unsupported stdio mode: {config.mode}")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the stdio MCP server."""
    parser = argparse.ArgumentParser(description="Semantic Layer MCP Stdio Server")
    parser.add_argument(
        "--mode",
        choices=("proxy", "local"),
        default="proxy",
        help="Execution mode: remote HTTPS proxy (default) or local in-process dev mode.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for `semantic-layer-mcp`."""
    args = parse_args(argv)
    config = load_stdio_config(mode=args.mode)
    mcp = create_stdio_mcp_server(config)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
