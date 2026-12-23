import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ValidationError
from starlette import status
from starlette.applications import Starlette
from starlette.types import ASGIApp, Receive, Scope, Send

from semantic_layer.auth.context import (
    AuthError,
    CallerContext,
    _safe_trace_id,
    caller_context_scope,
    enforce_mcp_token_scope,
    enforce_password_change_gate,
    extract_caller_context,
    get_current_caller,
    require_authenticated,
    reset_current_caller,
    set_current_caller,
    validate_local_caller,
    validate_mcp_token_caller,
)
from semantic_layer.config import (
    Settings,
    resolve_mcp_stateless_http,
    resolve_mcp_transport_settings,
)
from semantic_layer.observability import trace_span
from semantic_layer.retrieval.models import (
    AgentToolErrorPayload,
    ExplainQueryLineageRequest,
    GetModelDetailsRequest,
    LookupDimensionValuesRequest,
    SearchAssetsRequest,
)
from semantic_layer.service.agent_service import AgentServiceError, AgentToolService

_SQL_RESPONSE_KEYS = frozenset(
    {"sql", "compiled_sql", "lineage_sql", "query_sql", "sql_preview"}
)
_SQL_ERROR_KEYS = frozenset({"message", "detail", "error"})
_SQL_STATEMENT = re.compile(
    r"\b(?:SELECT|WITH|INSERT|UPDATE|DELETE|MERGE|SET|KILL|CREATE|ALTER|DROP|"
    r"TRUNCATE|GRANT|REVOKE|CALL|EXPLAIN|SHOW|DESCRIBE|USE|BEGIN|COMMIT|"
    r"ROLLBACK|VACUUM|ANALYZE)\b",
    re.IGNORECASE,
)
_SQL_SYNTAX = re.compile(
    r"(?:\s|^)(?:FROM|INTO|TABLE|DATABASE|SCHEMA|VIEW|INDEX|QUERY|TIMEOUT|"
    r"BACKEND|WHERE|JOIN|SET|VALUES|USING|ON|TO|AS|OR|AND|\(|;)",
    re.IGNORECASE,
)


def _looks_like_sql(value: str) -> bool:
    """Require SQL syntax in addition to a keyword to avoid redacting prose."""
    return bool(_SQL_STATEMENT.search(value)) and bool(_SQL_SYNTAX.search(value))


def redact_sql_response(payload: Any, *, can_view_compiled_sql: bool) -> Any:
    """Redact SQL-bearing response fields at the MCP/REST serialization boundary."""
    if can_view_compiled_sql:
        return payload
    if isinstance(payload, dict):
        redacted: dict[Any, Any] = {}
        for key, value in payload.items():
            key_name = str(key).lower()
            if (
                not isinstance(value, bool)
                and (key_name in _SQL_RESPONSE_KEYS or key_name.endswith("_sql"))
            ) or (
                key_name in _SQL_ERROR_KEYS
                and isinstance(value, str)
                and _looks_like_sql(value)
            ):
                redacted[key] = "[redacted]"
            else:
                redacted[key] = redact_sql_response(value, can_view_compiled_sql=False)
        return redacted
    if isinstance(payload, list):
        return [
            redact_sql_response(item, can_view_compiled_sql=False) for item in payload
        ]
    if isinstance(payload, str):
        if _looks_like_sql(payload):
            return "[redacted]"
        try:
            nested = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            return payload
        if isinstance(nested, (dict, list)):
            return json.dumps(
                redact_sql_response(nested, can_view_compiled_sql=False),
                separators=(",", ":"),
            )
    return payload


def _redact_serialized_body(body: bytes, content_type: bytes) -> bytes:
    if content_type.startswith(b"application/json"):
        content = redact_sql_response(json.loads(body), can_view_compiled_sql=False)
        return json.dumps(content, separators=(",", ":")).encode()
    if content_type.startswith(b"text/event-stream"):
        lines = body.splitlines(keepends=True)
        redacted_lines: list[bytes] = []
        for line in lines:
            if line.startswith(b"data:"):
                prefix, raw_data = line.split(b":", 1)
                newline = (
                    b"\r\n"
                    if line.endswith(b"\r\n")
                    else b"\n" if line.endswith(b"\n") else b""
                )
                try:
                    content = redact_sql_response(
                        json.loads(raw_data.strip()), can_view_compiled_sql=False
                    )
                    line = prefix + b": " + json.dumps(
                        content, separators=(",", ":")
                    ).encode() + newline
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                    pass
            redacted_lines.append(line)
        return b"".join(redacted_lines)
    return body


def _split_sse_events(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Return complete SSE events and retain an incomplete trailing event."""
    events: list[bytes] = []
    start = 0
    while start < len(buffer):
        newline = buffer.find(b"\n\n", start)
        crlf_newline = buffer.find(b"\r\n\r\n", start)
        positions = [position for position in (newline, crlf_newline) if position >= 0]
        if not positions:
            break
        end = min(positions)
        delimiter_length = 4 if buffer[end : end + 4] == b"\r\n\r\n" else 2
        events.append(buffer[start : end + delimiter_length])
        start = end + delimiter_length
    return events, buffer[start:]


class SqlRedactionMiddleware:
    """Redact SQL only at an HTTP response boundary after authentication."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: Settings | None = None,
        mcp_only: bool = False,
        rest_only: bool = False,
    ) -> None:
        self.app = app
        self.settings = settings
        self.mcp_only = mcp_only
        self.rest_only = rest_only

    @staticmethod
    def _is_mcp_boundary(scope: Scope) -> bool:
        state = scope.get("state")
        return isinstance(state, dict) and state.get("semantic_layer_mcp_boundary") is True

    def _caller(self, scope: Scope, receive: Receive) -> CallerContext | None:
        from starlette.requests import Request

        caller = get_current_caller()
        if caller is not None:
            return caller
        request = Request(scope, receive=receive)
        app = scope.get("app")
        state = getattr(app, "state", None)
        settings = self.settings or getattr(state, "settings", None)
        if settings is None:
            return None
        try:
            return extract_caller_context(request, settings)
        except AuthError:
            return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        is_mcp = self._is_mcp_boundary(scope)
        is_mcp_path = scope.get("path", "").startswith("/mcp")
        if (
            scope.get("type") != "http"
            or (self.mcp_only and not is_mcp)
            or (not self.mcp_only and is_mcp)
            or (self.rest_only and is_mcp_path)
        ):
            await self.app(scope, receive, send)
            return

        body_parts: list[bytes] = []
        sse_buffer = b""
        content_type = b""
        caller_context: CallerContext | None = None
        event_stream = False
        passthrough = False

        async def capture(message: dict[str, Any]) -> None:
            nonlocal caller_context, content_type, event_stream, passthrough, sse_buffer
            if message["type"] == "http.response.start":
                caller_context = self._caller(scope, receive)
                headers = {
                    key.lower(): value for key, value in message.get("headers", [])
                }
                content_type = headers.get(b"content-type", b"")
                event_stream = content_type.startswith(b"text/event-stream")
                supported_content = content_type.startswith(
                    (b"application/json", b"text/event-stream")
                )
                passthrough = (
                    caller_context is not None and caller_context.can_view_compiled_sql
                ) or not supported_content
                if passthrough:
                    await send(message)
                    return
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"content-length"
                ]
                await send({**message, "headers": headers})
                return
            elif message["type"] == "http.response.body":
                if passthrough:
                    await send(message)
                    return
                if event_stream:
                    sse_buffer += message.get("body", b"")
                    events, sse_buffer = _split_sse_events(sse_buffer)
                    if not message.get("more_body", False) and sse_buffer:
                        events.append(sse_buffer)
                        sse_buffer = b""
                    redacted = b"".join(
                        _redact_serialized_body(event, content_type) for event in events
                    )
                    if redacted or not message.get("more_body", False):
                        await send(
                            {
                                **message,
                                "body": redacted,
                            }
                        )
                    return
                body_parts.append(message.get("body", b""))
                if not message.get("more_body", False):
                    body = b"".join(body_parts)
                    try:
                        body = _redact_serialized_body(body, content_type)
                    except (
                        UnicodeDecodeError,
                        json.JSONDecodeError,
                        TypeError,
                        ValueError,
                    ):
                        pass
                    await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, capture)


class _McpBoundaryMiddleware:
    """Mark the MCP transport before a mounted app rewrites its child path."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        state = dict(scope.get("state", {}))
        state["semantic_layer_mcp_boundary"] = True
        await self.app({**scope, "state": state}, receive, send)


class _AuthContextMiddleware:
    """Authenticate each MCP HTTP request and expose its caller to tool handlers."""

    def __init__(
        self,
        app: ASGIApp,
        settings: Settings | None,
        caller_context: CallerContext | None = None,
        user_store_provider: Callable[[], Any | None] | None = None,
        mcp_token_store_provider: Callable[[], Any | None] | None = None,
    ) -> None:
        self.app = app
        self.settings = settings
        self.caller_context = caller_context
        self.user_store_provider = user_store_provider
        self.mcp_token_store_provider = mcp_token_store_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        from starlette.requests import Request

        # Starlette mounts pass an empty child path for an exact mount such as
        # `/mcp`; normalize it before the transport sees it so `/mcp` and
        # `/mcp/` use the same endpoint without redirecting first.
        app_scope = {
            **scope,
            "path": "/" if scope.get("path") in {"", "/"} else scope["path"],
        }
        request = Request(scope, receive=receive)
        incoming_trace_id = _safe_trace_id(
            request.headers.get("x-trace-id") or request.headers.get("traceparent")
        )
        auth_error: AuthError | None = None
        http_error: HTTPException | None = None
        context: CallerContext | None = None
        with trace_span(
            "auth",
            trace_id=incoming_trace_id,
            attributes={"transport": "mcp"},
        ) as auth_span:
            try:
                if self.caller_context is not None:
                    context = self.caller_context
                else:
                    configured_settings = self.settings
                    if configured_settings is None:
                        app_state = getattr(request.app, "state", None)
                        configured_settings = getattr(app_state, "settings", None)
                    if configured_settings is None:
                        authorization = request.headers.get("Authorization", "")
                        has_hmac_headers = any(
                            request.headers.get(name)
                            for name in (
                                "X-SL-Auth-Context",
                                "X-SL-Signature",
                                "X-SL-Timestamp",
                            )
                        )
                        if (
                            not authorization.lower().startswith("bearer ")
                            and not has_hmac_headers
                        ):
                            raise AuthError("Authentication required")
                        raise AuthError(
                            "Authentication is not configured",
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                        )
                    context = extract_caller_context(request, configured_settings)
                if self.user_store_provider is not None:
                    context = await validate_local_caller(
                        request, context, self.user_store_provider()
                    )
                else:
                    context = await validate_local_caller(request, context)
                if self.mcp_token_store_provider is not None:
                    context = await validate_mcp_token_caller(
                        request, context, self.mcp_token_store_provider()
                    )
                else:
                    context = await validate_mcp_token_caller(request, context)
                enforce_password_change_gate(request, context)
                enforce_mcp_token_scope(request, context, is_mcp_transport=True)
                auth_span.set_attribute("sl.trace_id", context.trace_id)
            except AuthError as exc:
                auth_error = exc
                auth_span.record_exception(exc)
                auth_span.set_status(Status(StatusCode.ERROR, "AuthError"))
            except HTTPException as exc:
                http_error = exc
                auth_span.record_exception(exc)
                auth_span.set_status(Status(StatusCode.ERROR, "AuthError"))

        if auth_error is not None or http_error is not None or context is None:
            from starlette.responses import JSONResponse

            if http_error is not None:
                body = {"detail": http_error.detail}
                code = http_error.status_code
            else:
                assert auth_error is not None
                body = {"detail": auth_error.detail}
                code = auth_error.status_code
            await JSONResponse(
                body,
                status_code=code,
                headers={"X-Trace-Id": incoming_trace_id},
            )(scope, receive, send)
            return

        state = dict(app_scope.get("state", {}))
        state["sl_trace_id"] = context.trace_id
        app_scope["state"] = state

        async def send_with_trace_id(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(key.lower() == b"x-trace-id" for key, _ in headers):
                    headers.append((b"x-trace-id", context.trace_id.encode("utf-8")))
                    message = {**message, "headers": headers}
            await send(message)

        token = set_current_caller(context)
        try:
            await self.app(app_scope, receive, send_with_trace_id)
        finally:
            reset_current_caller(token)


def _transport_security(settings: Settings | None) -> TransportSecuritySettings:
    """Resolve transport security before FastMCP builds its HTTP application."""
    if settings is None:
        allowed_hosts, allowed_origins = resolve_mcp_transport_settings()
    else:
        allowed_hosts = settings.mcp_allowed_hosts
        allowed_origins = settings.mcp_allowed_origins
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def create_mcp_server(
    caller_context: CallerContext | None = None,
    *,
    settings: Settings | None = None,
    agent_service: AgentToolService | None = None,
    service_provider: Callable[[], AgentToolService | None] | None = None,
) -> FastMCP:
    """Create the MCP server with transport security resolved before app creation."""
    if settings is None:
        stateless_http = resolve_mcp_stateless_http()
    else:
        stateless_http = settings.mcp_stateless_http
    mcp = FastMCP(
        "semantic-layer",
        streamable_http_path="/",
        stateless_http=stateless_http,
        transport_security=_transport_security(settings),
    )

    def _resolve_service(caller: CallerContext) -> AgentToolService:
        resolved = (
            service_provider() if service_provider is not None else None
        ) or agent_service
        if resolved is None:
            payload = AgentToolErrorPayload(
                error_code="SERVICE_UNAVAILABLE",
                http_status=503,
                retryable_by_agent=True,
                message="Agent tool service is not configured.",
                trace_id=caller.trace_id,
            ).to_dict()
            raise ToolError(json.dumps(payload, separators=(",", ":")))
        return resolved

    async def _run_tool(
        call: Callable[[AgentToolService, CallerContext], Awaitable[BaseModel]],
    ) -> dict[str, Any]:
        transport_caller = get_current_caller()
        with caller_context_scope(caller_context):
            caller = require_authenticated()
            if caller.auth_type == "local":
                if (
                    transport_caller is None
                    or transport_caller.auth_type != "local"
                    or transport_caller.local_user_id != caller.local_user_id
                    or transport_caller.auth_version != caller.auth_version
                ):
                    raise ToolError("Local user tokens require validation by the MCP HTTP auth middleware")
                if caller.must_change_password:
                    raise ToolError("PASSWORD_CHANGE_REQUIRED")
            elif caller.auth_type == "mcp_token" and (
                transport_caller is None
                or transport_caller.auth_type != "mcp_token"
                or transport_caller.mcp_token_id != caller.mcp_token_id
            ):
                raise ToolError("MCP tokens require validation by the MCP HTTP auth middleware")
            service = _resolve_service(caller)
            try:
                response = await call(service, caller)
            except AgentServiceError as exc:
                redacted = redact_sql_response(
                    exc.to_dict(),
                    can_view_compiled_sql=caller.can_view_compiled_sql,
                )
                raise ToolError(json.dumps(redacted, separators=(",", ":"))) from exc
            except ValidationError as exc:
                safe_errors = [
                    {
                        "loc": [str(part) for part in err.get("loc", ())],
                        "msg": str(err.get("msg", "")),
                        "type": str(err.get("type", "")),
                    }
                    for err in exc.errors(include_url=False, include_input=False)
                ]
                err = AgentServiceError.sanitized(
                    error_code="INVALID_REQUEST",
                    http_status=422,
                    retryable_by_agent=True,
                    message="Tool request validation failed.",
                    details={"validation_errors": safe_errors},
                    trace_id=caller.trace_id,
                )
                redacted = redact_sql_response(
                    err.to_dict(),
                    can_view_compiled_sql=caller.can_view_compiled_sql,
                )
                raise ToolError(json.dumps(redacted, separators=(",", ":"))) from exc
            return redact_sql_response(
                response.model_dump(mode="json"),
                can_view_compiled_sql=caller.can_view_compiled_sql,
            )

    @mcp.tool()
    async def search_semantic_assets(
        query: str,
        domain: str | None = None,
        asset_types: list[str] | None = None,
        top_k: int = 5,
    ) -> dict[str, Any]:
        """Hybrid vector + BM25 search over semantic entities, metrics, glossary, and verified queries."""
        return await _run_tool(
            lambda svc, caller: svc.search_semantic_assets(
                SearchAssetsRequest.model_validate(
                    {
                        "query": query,
                        "domain": domain,
                        "asset_types": asset_types,
                        "top_k": top_k,
                    }
                ),
                caller,
            )
        )

    @mcp.tool()
    async def get_model_details(
        entity_names: list[str] | None = None,
        metric_names: list[str] | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve detailed entity dimensions, role-qualified relationships, metrics, and caveats."""
        return await _run_tool(
            lambda svc, caller: svc.get_model_details(
                GetModelDetailsRequest(
                    entity_names=entity_names,
                    metric_names=metric_names,
                    domain=domain,
                ),
                caller,
            )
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
        return await _run_tool(
            lambda svc, caller: svc.lookup_dimension_values(
                LookupDimensionValuesRequest(
                    entity=entity,
                    dimension=dimension,
                    keyword=keyword,
                    limit=limit,
                    domain=domain,
                ),
                caller,
            )
        )

    @mcp.tool()
    async def execute_semantic_query(dsl: dict[str, Any]) -> dict[str, Any]:
        """Compile and execute a deterministic Semantic Query DSL request."""
        return await _run_tool(
            lambda svc, caller: svc.execute_semantic_query(dsl, caller)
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
        return await _run_tool(
            lambda svc, caller: svc.execute_exploratory_query(dsl, caller)
        )

    @mcp.tool()
    async def explain_query_lineage(query_id: str) -> dict[str, Any]:
        """Return physical tables, formulas, applied filters, and SQL for a past query_id (P1)."""
        return await _run_tool(
            lambda svc, caller: svc.explain_query_lineage(
                ExplainQueryLineageRequest(query_id=query_id),
                caller,
            )
        )

    return mcp


def create_mcp_http_app(
    mcp: FastMCP,
    stateless_http: bool = True,
    *,
    settings: Settings | None = None,
    caller_context: CallerContext | None = None,
    user_store_provider: Callable[[], Any | None] | None = None,
    mcp_token_store_provider: Callable[[], Any | None] | None = None,
) -> Starlette:
    """Build Streamable HTTP and bind request or pinned caller context."""
    # FastMCP reads these settings while constructing the transport app. Apply
    # explicit settings here before that construction for callers using the
    # lower-level factory directly.
    mcp.settings.transport_security = _transport_security(settings)
    mcp.settings.stateless_http = stateless_http
    app = mcp.streamable_http_app()
    authenticated_app = _AuthContextMiddleware(
        app, settings, caller_context, user_store_provider, mcp_token_store_provider
    )
    return _McpBoundaryMiddleware(
        SqlRedactionMiddleware(authenticated_app, settings=settings, mcp_only=True)
    )  # type: ignore[return-value]
