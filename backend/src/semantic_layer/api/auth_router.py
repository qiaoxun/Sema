from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict

from semantic_layer.auth.admin import (
    is_admin,
    is_platform_admin,
    resolve_app_settings,
)
from semantic_layer.auth.context import CallerContext, require_caller_context

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class CallerIdentityResponse(BaseModel):
    """Authenticated caller identity, capabilities, and UI role flags."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str
    user_id: str
    roles: list[str]
    org_scopes: list[str]
    allow_unbounded_partition_scan: bool
    can_view_compiled_sql: bool
    trace_id: str
    is_admin: bool
    is_platform_admin: bool


@router.get("/me", response_model=CallerIdentityResponse)
async def get_current_identity(
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> CallerIdentityResponse:
    """Return the authenticated caller identity, capabilities, and admin role flags."""
    settings = resolve_app_settings(request)
    response.headers["X-Trace-Id"] = caller.trace_id
    return CallerIdentityResponse(
        tenant_id=caller.tenant_id,
        user_id=caller.user_id,
        roles=list(caller.roles),
        org_scopes=list(caller.org_scopes),
        allow_unbounded_partition_scan=caller.allow_unbounded_partition_scan,
        can_view_compiled_sql=caller.can_view_compiled_sql,
        trace_id=caller.trace_id,
        is_admin=is_admin(caller, settings),
        is_platform_admin=is_platform_admin(caller, settings),
    )
