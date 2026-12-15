from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette


def create_mcp_server() -> MCPServer:
    """Create the MCP server and register the five PRD semantic tools."""
    mcp = MCPServer("semantic-layer")

    @mcp.tool()
    async def search_semantic_assets(
        query: str,
        domain: str | None = None,
        asset_types: list[str] | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Hybrid vector + BM25 search over semantic entities, metrics, glossary, and verified queries."""
        raise NotImplementedError("Wired in Spec 05 retrieval service")

    @mcp.tool()
    async def get_model_details(
        entity_names: list[str] | None = None,
        metric_names: list[str] | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve detailed entity dimensions, role-qualified relationships, metrics, and caveats."""
        raise NotImplementedError("Wired in Spec 05 metadata service")

    @mcp.tool()
    async def lookup_dimension_values(
        entity: str,
        dimension: str,
        keyword: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Resolve spoken dimension aliases to physical warehouse codes."""
        raise NotImplementedError("Wired in Spec 05 enum lookup service")

    @mcp.tool()
    async def execute_semantic_query(dsl: dict[str, Any]) -> dict[str, Any]:
        """Compile and execute a deterministic Semantic Query DSL request."""
        raise NotImplementedError("Wired in Spec 03/04 compiler & execution engine")

    @mcp.tool()
    async def explain_query_lineage(query_id: str) -> dict[str, Any]:
        """Return physical tables, formulas, applied filters, and SQL for a past query_id (P1)."""
        raise NotImplementedError("P1 lineage endpoint")

    return mcp


def create_mcp_http_app(mcp: MCPServer, stateless_http: bool = True) -> Starlette:
    """Build the Streamable HTTP ASGI sub-app and initialize mcp.session_manager."""
    return mcp.streamable_http_app(
        streamable_http_path="/",
        stateless_http=stateless_http,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
