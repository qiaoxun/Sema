from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import inspect
import json
import math
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, ParamSpec, TypeVar
from uuid import UUID

import jwt
from fastapi import HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.config import Settings
from semantic_layer.observability import trace_span

_P = ParamSpec("_P")
_R = TypeVar("_R")

_CURRENT_CALLER: ContextVar[CallerContext | None] = ContextVar(
    "semantic_layer_caller_context", default=None
)


class CallerContext(BaseModel):
    """Verified caller identity and server-derived capabilities."""

    model_config = ConfigDict(frozen=True)

    tenant_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    roles: tuple[str, ...] = ()
    org_scopes: tuple[str, ...] = ()
    allow_unbounded_partition_scan: bool = False
    can_execute_exploratory_query: bool = False
    can_view_compiled_sql: bool = True
    trace_id: str = Field(min_length=1)
    auth_type: str | None = None
    local_user_id: UUID | None = None
    auth_version: int | None = None
    must_change_password: bool = False
    mcp_token_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class AuthError(Exception):
    """Authentication failure with an HTTP-compatible status code."""

    detail: str
    status_code: int = status.HTTP_401_UNAUTHORIZED

    def to_http_exception(self) -> HTTPException:
        return HTTPException(status_code=self.status_code, detail=self.detail)


def new_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex}"


def _safe_trace_id(value: Any) -> str:
    if isinstance(value, str) and 1 <= len(value) <= 128 and re.fullmatch(r"[A-Za-z0-9._:-]+", value):
        return value
    return new_trace_id()


def resolve_request_trace_id(headers: Any) -> str:
    """Resolve and validate incoming trace correlation headers or generate a new trace ID."""
    return _safe_trace_id(headers.get("x-trace-id") or headers.get("traceparent"))


def set_current_caller(context: CallerContext | None) -> Any:
    """Set the caller for the current request/task and return its reset token."""
    return _CURRENT_CALLER.set(context)


def reset_current_caller(token: Any) -> None:
    _CURRENT_CALLER.reset(token)


def get_current_caller() -> CallerContext | None:
    return _CURRENT_CALLER.get()


@contextmanager
def caller_context_scope(context: CallerContext | None) -> Iterator[None]:
    """Temporarily bind a pinned identity while preserving request context by default."""
    if context is None:
        yield
        return

    token = set_current_caller(context)
    try:
        yield
    finally:
        reset_current_caller(token)


def derive_capabilities(roles: tuple[str, ...], settings: Settings) -> dict[str, bool]:
    role_set = set(roles)
    return {
        "allow_unbounded_partition_scan": bool(role_set & set(settings.unbounded_scan_roles)),
        "can_execute_exploratory_query": bool(
            role_set & set(settings.exploratory_query_roles)
        ),
        "can_view_compiled_sql": not bool(role_set & set(settings.hide_sql_roles)),
    }


def context_from_pinned_identity(
    tenant_id: str,
    user_id: str,
    roles: tuple[str, ...],
    org_scopes: tuple[str, ...],
    settings: Settings,
) -> CallerContext:
    """Build a process-pinned stdio identity with server-derived capabilities."""
    if not tenant_id.strip() or not user_id.strip():
        raise AuthError("Pinned caller identity is incomplete", status.HTTP_401_UNAUTHORIZED)
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        org_scopes=org_scopes,
        trace_id=new_trace_id(),
        **derive_capabilities(roles, settings),
    )


def _claims_to_context(
    claims: dict[str, Any], settings: Settings, incoming_trace_id: str | None = None
) -> CallerContext:
    tenant_id = claims.get("tenant_id")
    user_id = claims.get("sub", claims.get("user_id"))
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise AuthError("Authenticated caller is missing tenant_id", status.HTTP_403_FORBIDDEN)
    if not isinstance(user_id, str) or not user_id.strip():
        raise AuthError("Authenticated caller is missing user_id", status.HTTP_403_FORBIDDEN)

    def _strings(name: str) -> tuple[str, ...]:
        value = claims.get(name, ())
        if isinstance(value, str):
            return (value,)
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
            return tuple(value)
        return ()

    roles = _strings("roles")
    auth_type = claims.get("auth_type")
    local_user_id: UUID | None = None
    auth_version: int | None = None
    must_change_password = False
    mcp_token_id: UUID | None = None
    resolved_auth_type: str | None = None
    if auth_type == "local":
        resolved_auth_type = "local"
        raw_user_id = claims.get("user_uuid")
        raw_auth_version = claims.get("auth_version")
        try:
            local_user_id = UUID(str(raw_user_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise AuthError("Invalid local user token") from exc
        if isinstance(raw_auth_version, bool) or not isinstance(raw_auth_version, int) or raw_auth_version < 0:
            raise AuthError("Invalid local user token")
        auth_version = raw_auth_version
        must_change_password = claims.get("must_change_password") is True
    elif auth_type == "mcp_token":
        resolved_auth_type = "mcp_token"
        raw_jti = claims.get("jti")
        try:
            mcp_token_id = UUID(str(raw_jti))
        except (ValueError, TypeError, AttributeError) as exc:
            raise AuthError("Invalid MCP token") from exc
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        org_scopes=_strings("org_scopes"),
        trace_id=_safe_trace_id(incoming_trace_id or claims.get("trace_id")),
        auth_type=resolved_auth_type,
        local_user_id=local_user_id,
        auth_version=auth_version,
        must_change_password=must_change_password,
        mcp_token_id=mcp_token_id,
        **derive_capabilities(roles, settings),
    )


def verify_jwt_token(
    token: str, settings: Settings, *, incoming_trace_id: str | None = None
) -> CallerContext:
    """Verify a bearer JWT and map its claims to a server-derived context."""
    if not token:
        raise AuthError("Missing bearer token")
    key = settings.jwt_secret.get_secret_value() if settings.jwt_secret else settings.jwt_public_key
    if not key:
        raise AuthError("JWT verification is not configured", status.HTTP_503_SERVICE_UNAVAILABLE)
    if settings.jwt_secret is None and key.lstrip().startswith("{"):
        try:
            key: Any = jwt.PyJWK.from_json(key)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise AuthError("Invalid JWT key configuration", status.HTTP_503_SERVICE_UNAVAILABLE) from exc
    options = {
        "require": ["exp"],
        "verify_iss": settings.jwt_issuer is not None,
        "verify_aud": settings.jwt_audience is not None,
    }
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=list(settings.jwt_algorithms),
            **({"issuer": settings.jwt_issuer} if settings.jwt_issuer is not None else {}),
            **({"audience": settings.jwt_audience} if settings.jwt_audience is not None else {}),
            options=options,
        )
    except jwt.PyJWTError as exc:
        raise AuthError("Invalid bearer token") from exc
    if not isinstance(claims, dict):
        raise AuthError("Invalid bearer token")
    return _claims_to_context(claims, settings, incoming_trace_id)


def issue_access_token(
    *,
    tenant_id: str,
    user_id: str,
    roles: Sequence[str] = (),
    org_scopes: Sequence[str] = (),
    settings: Settings,
    ttl_sec: int | None = None,
    now: int | None = None,
    local_user_id: UUID | None = None,
    auth_version: int | None = None,
    must_change_password: bool = False,
    auth_type: str | None = None,
    token_id: UUID | None = None,
) -> tuple[str, int]:
    """Mint a signed HS256 JWT carrying tenant, user, and RBAC/scope claims."""
    secret = settings.jwt_secret.get_secret_value() if settings.jwt_secret else None
    if not secret:
        raise AuthError(
            "Password login requires HS256 JWT configuration (SL_JWT_SECRET)",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if "HS256" not in settings.jwt_algorithms:
        raise AuthError(
            "HS256 must be enabled in jwt_algorithms to issue login tokens",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    effective_ttl = int(ttl_sec if ttl_sec is not None else settings.login_token_ttl_sec)
    issued_at = int(time.time()) if now is None else now
    claims: dict[str, Any] = {
        "tenant_id": tenant_id,
        "sub": user_id,
        "roles": list(roles),
        "org_scopes": list(org_scopes),
        "iat": issued_at,
        "exp": issued_at + effective_ttl,
    }
    if settings.jwt_issuer is not None:
        claims["iss"] = settings.jwt_issuer
    if settings.jwt_audience is not None:
        claims["aud"] = settings.jwt_audience
    if local_user_id is not None and auth_type == "mcp_token":
        raise ValueError("token cannot be both a local user JWT and an MCP token")
    if local_user_id is not None:
        if auth_version is None or auth_version < 0:
            raise ValueError("local JWT requires a non-negative auth_version")
        claims.update(
            {
                "auth_type": "local",
                "user_uuid": str(local_user_id),
                "auth_version": auth_version,
                "must_change_password": must_change_password,
            }
        )
    elif auth_type == "mcp_token":
        if token_id is None:
            raise ValueError("MCP token JWT requires a token_id (jti)")
        claims.update(
            {
                "auth_type": "mcp_token",
                "jti": str(token_id),
            }
        )
    token = jwt.encode(claims, secret, algorithm="HS256")
    return token, effective_ttl


def _decode_b64(value: str) -> bytes:
    normalized = value.replace("-", "+").replace("_", "/")
    padded = normalized + "=" * (-len(normalized) % 4)
    return base64.b64decode(padded.encode("ascii"), validate=True)


def verify_hmac_headers(
    headers: Any,
    settings: Settings,
    *,
    now: float | None = None,
    incoming_trace_id: str | None = None,
) -> CallerContext:
    """Verify the gateway-signed auth context headers."""
    encoded = headers.get("X-SL-Auth-Context")
    signature = headers.get("X-SL-Signature")
    timestamp_value = headers.get("X-SL-Timestamp")
    if not encoded or not signature or not timestamp_value:
        raise AuthError("Missing HMAC authentication headers")
    try:
        timestamp = float(timestamp_value)
    except (TypeError, ValueError) as exc:
        raise AuthError("Invalid HMAC timestamp") from exc
    if not math.isfinite(timestamp):
        raise AuthError("Invalid HMAC timestamp")
    current_time = time.time() if now is None else now
    if abs(current_time - timestamp) > settings.hmac_timestamp_skew_sec:
        raise AuthError("Expired HMAC timestamp")

    secret = settings.hmac_secret.get_secret_value() if settings.hmac_secret else None
    if not secret:
        raise AuthError("HMAC verification is not configured", status.HTTP_503_SERVICE_UNAVAILABLE)
    raw_json = encoded
    try:
        raw_json_bytes = raw_json.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AuthError("Invalid X-SL-Auth-Context header") from exc
    expected = hmac.new(
        secret.encode("utf-8"), f"{timestamp_value}.{raw_json}".encode(), hashlib.sha256
    ).digest()
    try:
        supplied: bytes
        if len(signature) == hashlib.sha256().digest_size * 2 and re.fullmatch(
            r"[0-9a-fA-F]+", signature
        ):
            supplied = bytes.fromhex(signature)
        else:
            # Accept both standard and URL-safe RFC 4648 base64 digests.
            supplied = _decode_b64(signature)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise AuthError("Invalid HMAC signature") from exc
    if len(supplied) != hashlib.sha256().digest_size:
        raise AuthError("Invalid HMAC signature")
    if not hmac.compare_digest(expected, supplied):
        raise AuthError("Invalid HMAC signature")

    try:
        payload_bytes = raw_json_bytes
        if not encoded.lstrip().startswith("{"):
            payload_bytes = _decode_b64(encoded)
        claims = json.loads(payload_bytes)
    except (binascii.Error, UnicodeDecodeError, UnicodeEncodeError, ValueError) as exc:
        raise AuthError("Invalid HMAC auth context") from exc
    if not isinstance(claims, dict):
        raise AuthError("Invalid HMAC auth context")
    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        raise AuthError("Invalid HMAC expiration")
    if exp <= current_time:
        raise AuthError("Expired HMAC auth context")
    return _claims_to_context(claims, settings, incoming_trace_id)


def extract_caller_context(request: Request, settings: Settings) -> CallerContext:
    """Authenticate a request using JWT first, then the signed gateway context."""
    headers = request.headers
    authorization = headers.get("Authorization", "")
    incoming_trace_id = headers.get("x-trace-id") or headers.get("traceparent")
    if authorization.lower().startswith("bearer "):
        return verify_jwt_token(
            authorization[7:].strip(), settings, incoming_trace_id=incoming_trace_id
        )
    if any(request.headers.get(name) for name in ("X-SL-Auth-Context", "X-SL-Signature", "X-SL-Timestamp")):
        return verify_hmac_headers(
            request.headers, settings, incoming_trace_id=incoming_trace_id
        )
    raise AuthError("Authentication required")


async def validate_local_caller(
    request: Request,
    context: CallerContext,
    user_store: Any | None = None,
) -> CallerContext:
    """Validate local JWT state against PostgreSQL on every request for immediate revocation."""
    if context.auth_type != "local":
        return context
    app_state = getattr(request.app, "state", None)
    user_store = user_store or getattr(app_state, "user_store", None)
    if user_store is None or context.local_user_id is None or context.auth_version is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "AUTH_STORE_UNAVAILABLE", "message": "Local authentication is unavailable"},
        )
    try:
        user = await user_store.get_by_id(context.local_user_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "AUTH_STORE_UNAVAILABLE", "message": "Local authentication is unavailable"},
        ) from exc
    if (
        user is None
        or not user.is_active
        or user.auth_version != context.auth_version
        or user.username != context.user_id
        or user.tenant_id != context.tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "LOCAL_SESSION_REVOKED", "message": "Session is no longer valid"},
        )
    return context.model_copy(update={"must_change_password": user.must_change_password})


def enforce_password_change_gate(request: Request, context: CallerContext) -> None:
    """Restrict forced-password-change sessions to identity and credential update routes."""
    if not context.must_change_password:
        return
    if request.url.path in {
        "/api/v1/auth/me",
        "/api/v1/auth/change-password",
        "/api/v1/auth/logout",
    }:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"error_code": "PASSWORD_CHANGE_REQUIRED", "message": "Change your password before continuing"},
    )


async def validate_mcp_token_caller(
    request: Request,
    context: CallerContext,
    mcp_token_store: Any | None = None,
) -> CallerContext:
    """Validate revocable MCP token state against PostgreSQL on every request."""
    if context.auth_type != "mcp_token":
        return context
    app_state = getattr(request.app, "state", None)
    token_store = mcp_token_store or getattr(app_state, "mcp_token_store", None)
    if token_store is None or context.mcp_token_id is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "AUTH_STORE_UNAVAILABLE", "message": "MCP token authentication is unavailable"},
        )
    try:
        record = await token_store.get_by_id(context.mcp_token_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "AUTH_STORE_UNAVAILABLE", "message": "MCP token authentication is unavailable"},
        ) from exc
    if (
        record is None
        or record.revoked_at is not None
        or record.status != "active"
        or record.tenant_id != context.tenant_id
        or record.subject != context.user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "MCP_TOKEN_REVOKED", "message": "MCP token is revoked, expired, or invalid"},
        )
    touch = getattr(token_store, "touch_last_used", None)
    if callable(touch):
        try:
            await touch(context.mcp_token_id)
        except Exception as exc:  # noqa: BLE001 — last_used_at tracking must never break agent requests
            import logging

            logging.getLogger(__name__).debug("mcp_token_touch_failed: %s", type(exc).__name__)
    return context


def enforce_mcp_token_scope(
    request: Request,
    context: CallerContext,
    *,
    is_mcp_transport: bool = False,
) -> None:
    """Restrict agent-scoped MCP tokens to /mcp, /api/v1/agent/*, and /api/v1/auth/me."""
    if context.auth_type != "mcp_token":
        return
    if is_mcp_transport:
        return
    path = request.url.path
    if path in {"/api/v1/auth/me", "/mcp"} or path.startswith(("/mcp/", "/api/v1/agent/")):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": "MCP_TOKEN_SCOPE_FORBIDDEN",
            "message": "MCP tokens are restricted to /mcp, /api/v1/agent/*, and /api/v1/auth/me",
        },
    )


async def require_caller_context(request: Request) -> AsyncIterator[CallerContext]:
    """Bind the verified request caller for the dependency's request lifetime."""
    app_state = getattr(request.app, "state", None)
    settings = getattr(app_state, "settings", None)
    incoming_trace_id = resolve_request_trace_id(request.headers)
    if settings is None:
        with trace_span("auth", trace_id=incoming_trace_id, attributes={"transport": "rest"}):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )

    with trace_span(
        "auth",
        trace_id=incoming_trace_id,
        attributes={"transport": "rest"},
    ) as auth_span:
        try:
            context = extract_caller_context(request, settings)
        except AuthError as exc:
            raise exc.to_http_exception() from exc
        auth_span.set_attribute("sl.trace_id", context.trace_id)

    context = await validate_local_caller(request, context)
    context = await validate_mcp_token_caller(request, context)
    enforce_password_change_gate(request, context)
    enforce_mcp_token_scope(request, context)
    request.state.sl_trace_id = context.trace_id
    token = set_current_caller(context)
    try:
        yield context
    finally:
        reset_current_caller(token)


def require_roles(*required_roles: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Guard a handler, returning 401 without identity and 403 without a role."""
    required = frozenset(required_roles)

    def decorator(function: Callable[_P, _R]) -> Callable[_P, _R]:
        if inspect.iscoroutinefunction(function):
            @wraps(function)
            async def async_wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
                _authorize(required)
                return await function(*args, **kwargs)  # type: ignore[misc]

            return async_wrapper  # type: ignore[return-value]

        @wraps(function)
        def sync_wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            _authorize(required)
            return function(*args, **kwargs)

        return sync_wrapper

    return decorator


def require_authenticated() -> CallerContext:
    """Return the current caller or reject unauthenticated tool execution."""
    context = get_current_caller()
    if context is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return context


def _authorize(required: frozenset[str]) -> None:
    context = require_authenticated()
    if required and not required.intersection(context.roles):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient role")
