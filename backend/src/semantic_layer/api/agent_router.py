from __future__ import annotations

import math
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from semantic_layer.agent.models import (
    AgentConversationDetail,
    AgentConversationPage,
    AgentConversationPublic,
    AgentRunEvent,
    AgentRunResult,
    CreateConversationRequest,
    RunFinishedEvent,
)
from semantic_layer.api.mcp_server import redact_sql_response
from semantic_layer.auth.context import CallerContext, require_caller_context
from semantic_layer.config import DEFAULT_AGENT_CONVERSATION_MAX_PER_USER
from semantic_layer.domain.dsl_schema import SemanticQueryDSL
from semantic_layer.retrieval.models import (
    ExecuteExploratoryQueryResponse,
    ExecuteSemanticQueryResponse,
    ExplainQueryLineageRequest,
    ExplainQueryLineageResponse,
    GetModelDetailsRequest,
    GetModelDetailsResponse,
    LookupDimensionValuesRequest,
    LookupDimensionValuesResponse,
    SearchAssetsRequest,
    SearchAssetsResponse,
)
from semantic_layer.service.agent_service import AgentServiceError, AgentToolService
from semantic_layer.storage.agent_conversations import AgentConversationStore

router = APIRouter(prefix="/api/v1/agent", tags=["agent"])


class ExecuteSemanticQueryToolRequest(BaseModel):
    """Wrapper payload accepting `{dsl: SemanticQueryDSL}` forwarded by MCP stdio proxy."""

    model_config = ConfigDict(extra="forbid")

    dsl: SemanticQueryDSL


def _get_agent_service(request: Request) -> AgentToolService:
    service = getattr(request.app.state, "agent_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent tool service is not configured",
        )
    return service


def _error_response(exc: AgentServiceError, caller: CallerContext) -> JSONResponse:
    content = redact_sql_response(
        exc.to_dict(),
        can_view_compiled_sql=caller.can_view_compiled_sql,
    )
    headers: dict[str, str] = {"X-Trace-Id": caller.trace_id}
    if exc.error_code == "RATE_LIMITED":
        retry_after = exc.error.details.get("retry_after_sec")
        if isinstance(retry_after, (int, float)):
            headers["Retry-After"] = str(max(1, math.ceil(float(retry_after))))
    return JSONResponse(status_code=exc.http_status, content=content, headers=headers)


async def _invoke_agent_tool(
    request: Request,
    response: Response,
    caller: CallerContext,
    call: Callable[[AgentToolService], Awaitable[BaseModel]],
) -> Any:
    response.headers["X-Trace-Id"] = caller.trace_id
    service = _get_agent_service(request)
    try:
        result = await call(service)
    except AgentServiceError as exc:
        return _error_response(exc, caller)
    return redact_sql_response(
        result.model_dump(mode="json"),
        can_view_compiled_sql=caller.can_view_compiled_sql,
    )


@router.get("/ping")
async def agent_ping(
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> dict[str, str]:
    """Scaffold liveness check for the OpenAPI agent tool router (Spec 05)."""
    response.headers["X-Trace-Id"] = caller.trace_id
    return {"status": "ok", "scope": "agent"}


@router.post("/tools/search_semantic_assets", response_model=SearchAssetsResponse)
async def search_semantic_assets(
    payload: SearchAssetsRequest,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Hybrid vector + BM25 search over semantic entities, metrics, glossary, and verified queries."""
    return await _invoke_agent_tool(
        request,
        response,
        caller,
        lambda svc: svc.search_semantic_assets(payload, caller),
    )


@router.post("/tools/get_model_details", response_model=GetModelDetailsResponse)
async def get_model_details(
    payload: GetModelDetailsRequest,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Retrieve detailed entity dimensions, role-qualified relationships, metrics, and caveats."""
    return await _invoke_agent_tool(
        request,
        response,
        caller,
        lambda svc: svc.get_model_details(payload, caller),
    )


@router.post("/tools/lookup_dimension_values", response_model=LookupDimensionValuesResponse)
async def lookup_dimension_values(
    payload: LookupDimensionValuesRequest,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Resolve spoken dimension aliases to physical warehouse codes."""
    return await _invoke_agent_tool(
        request,
        response,
        caller,
        lambda svc: svc.lookup_dimension_values(payload, caller),
    )


@router.post("/tools/execute_semantic_query", response_model=ExecuteSemanticQueryResponse)
async def execute_semantic_query(
    payload: ExecuteSemanticQueryToolRequest | SemanticQueryDSL,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Compile and execute a deterministic Semantic Query DSL request."""
    dsl = payload.dsl if isinstance(payload, ExecuteSemanticQueryToolRequest) else payload
    return await _invoke_agent_tool(
        request,
        response,
        caller,
        lambda svc: svc.execute_semantic_query(dsl, caller),
    )


@router.post(
    "/tools/execute_exploratory_query",
    response_model=ExecuteExploratoryQueryResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"type": "object"}}},
        }
    },
)
async def execute_exploratory_query(
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Compile and execute an explicitly unverified aggregate query from raw JSON."""
    body_error: str | None = None
    try:
        raw_body: Any = await request.json()
    except ValueError:
        raw_body = None
        body_error = "Request body must be valid JSON."
    return await _invoke_agent_tool(
        request,
        response,
        caller,
        lambda svc: svc.execute_exploratory_query(
            raw_body, caller, body_error=body_error
        ),
    )


@router.post("/tools/explain_query_lineage", response_model=ExplainQueryLineageResponse)
async def explain_query_lineage(
    payload: ExplainQueryLineageRequest,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Return physical tables, formulas, applied filters, and SQL for a past query_id (P1)."""
    return await _invoke_agent_tool(
        request,
        response,
        caller,
        lambda svc: svc.explain_query_lineage(payload, caller),
    )


def _sse_frame(event: BaseModel) -> str:
    """Serialize one run event as a single SSE message (blank-line delimited)."""
    return f"data: {event.model_dump_json()}\n\n"


def _get_conversation_store(request: Request) -> AgentConversationStore:
    store = getattr(request.app.state, "agent_conversation_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Conversation storage is not configured",
        )
    return store


def _max_conversations_per_user(request: Request) -> int:
    """Read the cap from the live settings object so hot changes apply without a rebuild."""
    settings = getattr(request.app.state, "settings", None)
    return getattr(settings, "agent_conversation_max_per_user", DEFAULT_AGENT_CONVERSATION_MAX_PER_USER)


def _conversation_error(
    *,
    error_code: str,
    http_status: int,
    message: str,
    caller: CallerContext,
    details: dict[str, Any] | None = None,
    suggested_fix: str = "",
) -> AgentServiceError:
    return AgentServiceError.sanitized(
        error_code=error_code,
        http_status=http_status,
        retryable_by_agent=http_status >= 500,
        message=message,
        details=details or {},
        suggested_fix=suggested_fix,
        trace_id=caller.trace_id,
    )


def _not_found(conversation_id: UUID, caller: CallerContext) -> AgentServiceError:
    return _conversation_error(
        error_code="CONVERSATION_NOT_FOUND",
        http_status=404,
        message="Conversation not found.",
        details={"conversation_id": str(conversation_id)},
        suggested_fix="List your conversations with GET /api/v1/agent/conversations.",
        caller=caller,
    )


async def _call_store(
    request: Request,
    caller: CallerContext,
    call: Callable[[AgentConversationStore], Awaitable[Any]],
) -> Any:
    """Run a conversation-store call; storage faults surface as a self-healing 503 envelope."""
    store = _get_conversation_store(request)
    try:
        return await call(store)
    except Exception as exc:
        raise _conversation_error(
            error_code="AGENT_CONVERSATION_UNAVAILABLE",
            http_status=503,
            message="Conversation storage is temporarily unavailable.",
            suggested_fix="Retry the request.",
            caller=caller,
        ) from exc


@router.post(
    "/conversations",
    response_model=AgentConversationPublic,
    status_code=status.HTTP_201_CREATED,
)
async def create_conversation(
    payload: CreateConversationRequest,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Start an empty conversation; its title derives from the first question unless one is given.

    Conversations are private to the caller and capped per user (oldest are pruned on create).
    """
    response.headers["X-Trace-Id"] = caller.trace_id
    try:
        return await _call_store(
            request,
            caller,
            lambda store: store.create(
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                title=payload.title,
                max_per_user=_max_conversations_per_user(request),
            ),
        )
    except AgentServiceError as exc:
        return _error_response(exc, caller)


@router.get("/conversations", response_model=AgentConversationPage)
async def list_conversations(
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Any:
    """List the caller's conversations, newest first, as summaries (turn payloads are not loaded)."""
    response.headers["X-Trace-Id"] = caller.trace_id
    try:
        return await _call_store(
            request,
            caller,
            lambda store: store.list_conversations(
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
                limit=limit,
                offset=offset,
            ),
        )
    except AgentServiceError as exc:
        return _error_response(exc, caller)


@router.get("/conversations/{conversation_id}", response_model=AgentConversationDetail)
async def get_conversation(
    conversation_id: UUID,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Any:
    """Load one of the caller's conversations with its turns; stored results are re-redacted for the caller."""
    response.headers["X-Trace-Id"] = caller.trace_id
    try:
        detail = await _call_store(
            request,
            caller,
            lambda store: store.get_conversation(
                conversation_id=conversation_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
            ),
        )
    except AgentServiceError as exc:
        return _error_response(exc, caller)
    if detail is None:
        return _error_response(_not_found(conversation_id, caller), caller)
    return redact_sql_response(
        detail.model_dump(mode="json"), can_view_compiled_sql=caller.can_view_compiled_sql
    )


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Response:
    """Delete one of the caller's conversations and its turns."""
    try:
        deleted = await _call_store(
            request,
            caller,
            lambda store: store.delete_conversation(
                conversation_id=conversation_id,
                tenant_id=caller.tenant_id,
                user_id=caller.user_id,
            ),
        )
    except AgentServiceError as exc:
        return _error_response(exc, caller)
    if not deleted:
        return _error_response(_not_found(conversation_id, caller), caller)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"X-Trace-Id": caller.trace_id})


@router.post(
    "/ask",
    response_model=AgentRunResult,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def ask_agent(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> Response:
    """Answer a natural-language question through the built-in agent tool loop.

    Sends ``Accept: text/event-stream`` to receive run events live; otherwise the complete
    ``AgentRunResult`` is returned as JSON once the run finishes. Pre-flight failures
    (validation, agent not configured, rate limit) are returned as self-healing HTTP errors.
    """
    runner = getattr(request.app.state, "agent_runner", None)
    if runner is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent runner is not configured",
        )
    try:
        raw_body: Any = await request.json()
    except ValueError:
        raw_body = None
    try:
        prepared = await runner.prepare(raw_body, caller)
    except AgentServiceError as exc:
        return _error_response(exc, caller)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Trace-Id": caller.trace_id,
    }
    if "text/event-stream" in request.headers.get("accept", "").lower():

        async def stream() -> AsyncIterator[str]:
            async for event in runner.run(prepared):
                yield _sse_frame(event)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers=headers,
        )

    events: list[AgentRunEvent] = []
    finished: RunFinishedEvent | None = None
    async for event in runner.run(prepared):
        events.append(event)
        if isinstance(event, RunFinishedEvent):
            finished = event
    assert finished is not None  # runner.run always terminates with RunFinishedEvent
    payload = AgentRunResult(events=events, finished=finished).model_dump(mode="json")
    return JSONResponse(
        content=redact_sql_response(payload, can_view_compiled_sql=caller.can_view_compiled_sql),
        headers={"X-Trace-Id": caller.trace_id},
    )
