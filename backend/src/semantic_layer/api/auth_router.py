from __future__ import annotations

import ipaddress
import logging
import math
from typing import Annotated, Literal
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.auth.admin import (
    is_admin,
    is_platform_admin,
    resolve_app_settings,
)
from semantic_layer.auth.context import (
    AuthError,
    CallerContext,
    derive_capabilities,
    issue_access_token,
    require_caller_context,
    resolve_request_trace_id,
)
from semantic_layer.auth.passwords import dummy_verify, verify_password
from semantic_layer.config import Settings
from semantic_layer.retrieval.rate_limiter import RateLimiter, RateLimitExceeded
from semantic_layer.storage.login_rate_limiter import PostgresLoginRateLimiter
from semantic_layer.storage.user_management import (
    UserManagementStore,
    UserNotFoundError,
    UserVersionConflictError,
)
from semantic_layer.storage.users import PostgresUserStore

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
_logger = logging.getLogger(__name__)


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
    must_change_password: bool = False


class LoginRequest(BaseModel):
    """Username and password credentials for interactive console/API sign-in."""

    model_config = ConfigDict(frozen=True)

    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class LoginResponse(BaseModel):
    """Signed JWT access token and resolved caller identity."""

    model_config = ConfigDict(frozen=True)

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    caller: CallerIdentityResponse


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


def _to_identity_response(caller: CallerContext, settings: Settings) -> CallerIdentityResponse:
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
        must_change_password=caller.must_change_password,
    )


def _client_ip(request: Request, settings: Settings) -> str:
    peer = request.client.host if request.client and request.client.host else "unknown"
    try:
        peer_ip = ipaddress.ip_address(peer)
        trusted = tuple(ipaddress.ip_network(item) for item in settings.trusted_proxy_ips)
    except ValueError:
        return peer
    if not any(peer_ip in network for network in trusted):
        return peer

    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        try:
            chain = [ipaddress.ip_address(item.strip()) for item in forwarded_for.split(",")]
        except ValueError:
            return peer
        for address in reversed([*chain, peer_ip]):
            if not any(address in network for network in trusted):
                return str(address)
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        try:
            return str(ipaddress.ip_address(real_ip.strip()))
        except ValueError:
            return peer
    return peer


def _resolve_login_rate_limiter(request: Request, settings: Settings) -> RateLimiter:
    app_state = getattr(request.app, "state", None)
    existing = getattr(app_state, "login_rate_limiter", None)
    if existing is not None:
        return existing
    meta_db = getattr(app_state, "meta_db", None)
    if meta_db is None:
        meta_db = getattr(getattr(app_state, "user_store", None), "_db", None)
    if meta_db is not None:
        limiter = PostgresLoginRateLimiter(
            meta_db,
            capacity=settings.login_rate_limit_max_attempts,
            refill_per_sec=(
                settings.login_rate_limit_max_attempts / settings.login_rate_limit_window_sec
            ),
            key=settings.master_key.get_secret_value(),
        )
        app_state.login_rate_limiter = limiter
        return limiter
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"error_code": "LOGIN_RATE_LIMITER_UNAVAILABLE", "message": "Password login is unavailable"},
    )


async def _consume_login_limit(limiter: RateLimiter, key: str) -> None:
    try:
        await limiter.consume(key)
    except RateLimitExceeded as exc:
        retry_after = max(1, math.ceil(exc.retry_after_sec))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "error_code": "RATE_LIMITED",
                "message": f"Too many login attempts; retry in {retry_after}s",
            },
            headers={"Retry-After": str(retry_after)},
        ) from exc


def _resolve_user_store(request: Request) -> PostgresUserStore:
    app_state = getattr(request.app, "state", None)
    user_store = getattr(app_state, "user_store", None)
    if user_store is not None:
        return user_store
    meta_db = getattr(app_state, "meta_db", None)
    if meta_db is not None:
        return PostgresUserStore(meta_db)
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "error_code": "USER_STORE_UNAVAILABLE",
            "message": "User authentication store is not initialized",
        },
    )


async def _record_auth_event(
    request: Request,
    *,
    tenant_id: str,
    username: str,
    target_user_id: UUID | None,
    action: str,
    trace_id: str,
    success: bool,
) -> None:
    audit_store = getattr(request.app.state, "admin_audit_store", None)
    if audit_store is None:
        return
    try:
        await audit_store.record_auth_event(
            tenant_id=tenant_id,
            actor_user_id=username,
            target_user_id=target_user_id,
            target_username=username,
            action=action,
            trace_id=trace_id,
            success=success,
        )
    except Exception:
        _logger.exception("auth_audit_write_failed", extra={"action": action})


@router.get("/me", response_model=CallerIdentityResponse)
async def get_current_identity(
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> CallerIdentityResponse:
    """Return the authenticated caller identity, capabilities, and admin role flags."""
    settings = resolve_app_settings(request)
    response.headers["X-Trace-Id"] = caller.trace_id
    return _to_identity_response(caller, settings)


@router.post("/login", response_model=LoginResponse)
async def login_with_password(
    payload: LoginRequest,
    request: Request,
    response: Response,
) -> LoginResponse:
    """Verify username/password credentials and return a signed HS256 bearer JWT."""
    settings = resolve_app_settings(request)
    trace_id = resolve_request_trace_id(request.headers)
    response.headers["X-Trace-Id"] = trace_id

    clean_username = payload.username.strip()
    if not clean_username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error_code": "INVALID_CREDENTIALS",
                "message": "Invalid username or password",
            },
        )

    limiter = _resolve_login_rate_limiter(request, settings)
    client_ip = _client_ip(request, settings)
    await _consume_login_limit(limiter, f"login-ip:{client_ip}")

    # Validate HS256 signing support before running password verification work.
    if not settings.jwt_secret or "HS256" not in settings.jwt_algorithms:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error_code": "LOGIN_UNAVAILABLE",
                "message": "Password login requires HS256 JWT configuration (SL_JWT_SECRET)",
            },
        )

    user_store = _resolve_user_store(request)
    await _consume_login_limit(limiter, f"login-account:{clean_username.casefold()}")
    user = await user_store.get_by_username(clean_username)
    if user is None:
        await anyio.to_thread.run_sync(dummy_verify, payload.password)
        await _record_auth_event(
            request, tenant_id="unknown", username=clean_username, target_user_id=None,
            action="auth.login_failure", trace_id=trace_id, success=False,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error_code": "INVALID_CREDENTIALS",
                "message": "Invalid username or password",
            },
        )

    verified = await anyio.to_thread.run_sync(
        verify_password, payload.password, user.password_hash
    )
    if not verified:
        await _record_auth_event(
            request, tenant_id=user.tenant_id, username=user.username, target_user_id=user.id,
            action="auth.login_failure", trace_id=trace_id, success=False,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error_code": "INVALID_CREDENTIALS",
                "message": "Invalid username or password",
            },
        )

    if not user.is_active:
        await _record_auth_event(
            request, tenant_id=user.tenant_id, username=user.username, target_user_id=user.id,
            action="auth.login_disabled", trace_id=trace_id, success=False,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "ACCOUNT_DISABLED",
                "message": "User account is disabled",
            },
        )

    record_login = getattr(user_store, "record_login", None)
    if not callable(record_login):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "USER_STORE_UNAVAILABLE", "message": "Account state cannot be verified"},
        )
    try:
        recorded = await record_login(
            user.id,
            expected_version=user.version,
            expected_auth_version=user.auth_version,
        )
    except Exception as exc:
        _logger.exception("user_login_timestamp_update_failed", extra={"user_id": str(user.id)})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "AUTH_STORE_UNAVAILABLE", "message": "Local authentication is unavailable"},
        ) from exc
    if not recorded:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USER_VERSION_CONFLICT", "message": "Account changed; sign in again"},
        )

    try:
        access_token, expires_in = issue_access_token(
            tenant_id=user.tenant_id,
            user_id=user.username,
            roles=user.roles,
            org_scopes=user.org_scopes,
            settings=settings,
            ttl_sec=min(settings.login_token_ttl_sec, 600) if user.must_change_password else None,
            local_user_id=user.id,
            auth_version=user.auth_version,
            must_change_password=user.must_change_password,
        )
    except AuthError as exc:
        raise exc.to_http_exception() from exc

    caller = CallerContext(
        tenant_id=user.tenant_id,
        user_id=user.username,
        roles=user.roles,
        org_scopes=user.org_scopes,
        trace_id=trace_id,
        auth_type="local",
        local_user_id=user.id,
        auth_version=user.auth_version,
        must_change_password=user.must_change_password,
        **derive_capabilities(user.roles, settings),
    )
    await _record_auth_event(
        request, tenant_id=user.tenant_id, username=user.username, target_user_id=user.id,
        action="auth.login_success", trace_id=trace_id, success=True,
    )
    return LoginResponse(
        access_token=access_token,
        expires_in=expires_in,
        caller=_to_identity_response(caller, settings),
    )


@router.post("/change-password", response_model=LoginResponse)
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> LoginResponse:
    """Change a local password and return a replacement unrestricted token."""
    if caller.auth_type != "local" or caller.local_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "LOCAL_ACCOUNT_REQUIRED", "message": "Local account required"},
        )
    user_store = _resolve_user_store(request)
    user = await user_store.get_by_id(caller.local_user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid session")
    if caller.auth_version is None or user.auth_version != caller.auth_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USER_VERSION_CONFLICT", "message": "Account changed; sign in again"},
        )
    verified = await anyio.to_thread.run_sync(
        verify_password, payload.current_password, user.password_hash
    )
    if not verified:
        await _record_auth_event(
            request, tenant_id=user.tenant_id, username=user.username, target_user_id=user.id,
            action="auth.password_change_failure", trace_id=caller.trace_id, success=False,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "INVALID_CREDENTIALS", "message": "Current password is incorrect"},
        )
    management_store = getattr(request.app.state, "user_management_store", None)
    if management_store is None:
        meta_db = getattr(request.app.state, "meta_db", None)
        if meta_db is not None:
            management_store = UserManagementStore(meta_db)
            request.app.state.user_management_store = management_store
    if management_store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "USER_MANAGEMENT_UNAVAILABLE", "message": "Password change is unavailable"},
        )
    try:
        updated = await management_store.change_password(
            user.id,
            password=payload.new_password,
            expected_version=user.version,
            actor=caller,
        )
    except (UserNotFoundError, UserVersionConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USER_VERSION_CONFLICT", "message": "Account changed; sign in again"},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USER_VERSION_CONFLICT", "message": "Account changed; sign in again"},
        )
    settings = resolve_app_settings(request)
    try:
        access_token, expires_in = issue_access_token(
            tenant_id=updated.tenant_id,
            user_id=updated.username,
            roles=updated.roles,
            org_scopes=updated.org_scopes,
            settings=settings,
            local_user_id=updated.id,
            auth_version=updated.auth_version,
        )
    except AuthError as exc:
        raise exc.to_http_exception() from exc
    new_caller = CallerContext(
        tenant_id=updated.tenant_id,
        user_id=updated.username,
        roles=updated.roles,
        org_scopes=updated.org_scopes,
        trace_id=caller.trace_id,
        auth_type="local",
        local_user_id=updated.id,
        auth_version=updated.auth_version,
        **derive_capabilities(updated.roles, settings),
    )
    response.headers["X-Trace-Id"] = caller.trace_id
    return LoginResponse(
        access_token=access_token,
        expires_in=expires_in,
        caller=_to_identity_response(new_caller, settings),
    )
