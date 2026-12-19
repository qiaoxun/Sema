from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

from semantic_layer.auth.context import CallerContext, require_caller_context
from semantic_layer.config import Settings


def resolve_app_settings(request: Request) -> Settings:
    """Resolve Settings from FastAPI app state, falling back to environment settings."""
    app_state = getattr(request.app, "state", None)
    app_settings = getattr(app_state, "settings", None)
    return app_settings if isinstance(app_settings, Settings) else Settings()


def is_admin(caller: CallerContext, settings: Settings) -> bool:
    """Return True when the caller holds any configured admin or platform_admin role."""
    allowed_roles = set(settings.admin_roles) | set(settings.platform_admin_roles)
    return bool(set(caller.roles) & allowed_roles)


def is_platform_admin(caller: CallerContext, settings: Settings) -> bool:
    """Return True when the caller holds any configured platform_admin role."""
    return bool(set(caller.roles) & set(settings.platform_admin_roles))


async def require_admin_caller(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> CallerContext:
    """Require at least one admin or platform_admin role on the authenticated caller."""
    settings = resolve_app_settings(request)
    if not is_admin(caller, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ADMIN_FORBIDDEN",
                "message": "Admin role required",
            },
        )
    return caller


async def require_platform_admin_caller(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> CallerContext:
    """Require a configured platform_admin role on the authenticated caller."""
    settings = resolve_app_settings(request)
    if not is_platform_admin(caller, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "PLATFORM_ADMIN_REQUIRED",
                "message": "Platform administrator role required",
            },
        )
    return caller


def assert_tenant_access(
    caller: CallerContext,
    resource_tenant_id: str | None,
    *,
    settings: Settings,
) -> None:
    """Enforce tenant ownership for tenant admins while allowing platform admins globally."""
    if is_platform_admin(caller, settings):
        return
    if resource_tenant_id is not None and resource_tenant_id == caller.tenant_id:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": "TENANT_FORBIDDEN",
            "message": "Resource belongs to another tenant",
        },
    )


__all__ = [
    "assert_tenant_access",
    "is_admin",
    "is_platform_admin",
    "require_admin_caller",
    "require_platform_admin_caller",
    "resolve_app_settings",
]
