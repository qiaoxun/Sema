import argparse
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr

from semantic_layer.api.mcp_server import create_mcp_server
from semantic_layer.auth.context import (
    CallerContext,
    context_from_pinned_identity,
    verify_jwt_token,
)
from semantic_layer.config import Settings
from semantic_layer.service.agent_service import AgentToolService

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
    allow_insecure_http: bool = False


def _parse_csv_env(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _require_env(name: str, mode: StdioMode) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} environment variable is required in {mode} mode")
    return value


def _allow_insecure_http() -> bool:
    return os.getenv("SL_STDIO_ALLOW_INSECURE_HTTP", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _validate_server_url(value: str, *, allow_insecure_http: bool) -> str:
    server_url = value.rstrip("/")
    parsed = urlparse(server_url)
    if parsed.scheme != "https" and not (allow_insecure_http and parsed.scheme == "http"):
        raise ValueError("SL_SERVER_URL must use HTTPS")
    if not parsed.netloc:
        raise ValueError("SL_SERVER_URL must include a host")
    return server_url


def load_stdio_config(mode: StdioMode = "proxy") -> StdioConfig:
    """Load and validate stdio MCP configuration from process environment variables."""
    if mode == "proxy":
        auth_token = os.getenv("SL_STDIO_AUTH_JWT", "").strip()
        if not auth_token:
            return _load_pinned_config(mode)
        server_url = _validate_server_url(
            _require_env("SL_SERVER_URL", mode),
            allow_insecure_http=_allow_insecure_http(),
        )
        return StdioConfig(
            mode="proxy",
            server_url=server_url,
            auth_token=auth_token,
            allow_insecure_http=_allow_insecure_http(),
        )

    if mode == "local":
        auth_token = os.getenv("SL_STDIO_AUTH_JWT", "").strip()
        if auth_token:
            return StdioConfig(mode="local", auth_token=auth_token)
        return _load_pinned_config(mode)

    raise ValueError(f"Unsupported stdio mode: {mode}")


def _load_pinned_config(mode: StdioMode) -> StdioConfig:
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


def _stdio_auth_settings() -> Settings:
    """Load only authentication settings for local stdio mode."""
    raw_algorithms = os.getenv("SL_JWT_ALGORITHMS", "HS256")
    algorithms = tuple(item.strip() for item in raw_algorithms.split(",") if item.strip())
    jwt_secret = os.getenv("SL_JWT_SECRET", "").strip()
    return Settings(
        meta_db_dsn="stdio-unused",
        master_key="stdio-unused",
        jwt_secret=SecretStr(jwt_secret) if jwt_secret else None,
        jwt_public_key=os.getenv("SL_JWT_PUBLIC_KEY") or None,
        jwt_algorithms=algorithms,
        jwt_issuer=os.getenv("SL_JWT_ISSUER") or None,
        jwt_audience=os.getenv("SL_JWT_AUDIENCE") or None,
        unbounded_scan_roles=_parse_csv_env(os.getenv("SL_UNBOUNDED_SCAN_ROLES")),
        hide_sql_roles=_parse_csv_env(os.getenv("SL_HIDE_SQL_ROLES")),
        _env_file=None,
    )


def build_local_caller_context(
    config: StdioConfig, settings: Settings | None = None
) -> CallerContext:
    """Build the immutable process-pinned CallerContext for local stdio mode."""
    auth_settings = settings if settings is not None else _stdio_auth_settings()
    if config.auth_token:
        return verify_jwt_token(config.auth_token, auth_settings)
    if not config.tenant_id or not config.user_id:
        raise ValueError("Local stdio mode requires tenant_id and user_id")
    return context_from_pinned_identity(
        config.tenant_id,
        config.user_id,
        config.roles,
        config.org_scopes,
        auth_settings,
    )


async def _forward_tool_call(
    config: StdioConfig,
    tool_name: str,
    arguments: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    if not config.server_url or not config.auth_token:
        raise ValueError("Proxy stdio mode requires server_url and auth_token")
    _validate_server_url(
        config.server_url,
        allow_insecure_http=config.allow_insecure_http,
    )

    url = f"{config.server_url.rstrip('/')}/api/v1/agent/tools/{tool_name}"
    headers = {"Authorization": f"Bearer {config.auth_token}"}
    payload = {key: value for key, value in arguments.items() if value is not None}

    async with httpx.AsyncClient(transport=transport, timeout=30.0) as client:
        response = await client.post(url, json=payload, headers=headers)
        if response.is_error:
            try:
                err_body = response.json()
            except ValueError:
                err_body = None
            if (
                isinstance(err_body, dict)
                and "error_code" in err_body
                and "trace_id" in err_body
            ):
                raise ToolError(json.dumps(err_body, separators=(",", ":")))
            response.raise_for_status()
        body = response.json()

    if not isinstance(body, dict):
        raise TypeError(f"Expected JSON object from {url}, got {type(body).__name__}")
    return body


def create_proxy_mcp_server(
    config: StdioConfig,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastMCP:
    """Create a proxy MCP server forwarding the five PRD tools over HTTPS with Bearer auth."""
    if not config.server_url or not config.auth_token:
        raise ValueError("Proxy stdio mode requires server_url and auth_token")
    _validate_server_url(config.server_url, allow_insecure_http=config.allow_insecure_http)

    mcp = FastMCP("semantic-layer")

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
        keyword: str = "",
        limit: int = 10,
        domain: str | None = None,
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
                "domain": domain,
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
    async def execute_exploratory_query(dsl: dict[str, Any]) -> dict[str, Any]:
        """Compile and execute an explicitly unverified ad hoc aggregate query.

        Workflow guidance:
        1. Call search_semantic_assets first and prefer governed metrics when one fits.
        2. Use this tool only when no governed metric answers the question.
        3. Select a single explicit exploratory-enabled root_entity.
        4. Use only fields and relationships returned as exploratory-compatible by get_model_details.
        5. Always explain to the user that the result is an unverified temporary calculation.
        """
        return await _forward_tool_call(
            config,
            "execute_exploratory_query",
            dsl,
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
    settings: Settings | None = None,
    agent_service: AgentToolService | None = None,
) -> FastMCP:
    """Create the MCP server configured for either remote HTTPS proxy or local dev mode."""
    if config.mode == "proxy":
        return create_proxy_mcp_server(config, transport=transport)

    if config.mode == "local":
        caller_context = build_local_caller_context(config, settings)
        kwargs: dict[str, Any] = {}
        if settings is not None:
            kwargs["settings"] = settings
        if agent_service is not None:
            kwargs["agent_service"] = agent_service
        return create_mcp_server(caller_context=caller_context, **kwargs)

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
