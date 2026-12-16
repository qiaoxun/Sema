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
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, ParamSpec, TypeVar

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
    can_view_compiled_sql: bool = True
    trace_id: str = Field(min_length=1)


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
    return CallerContext(
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        org_scopes=_strings("org_scopes"),
        trace_id=_safe_trace_id(incoming_trace_id or claims.get("trace_id")),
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


async def require_caller_context(request: Request) -> AsyncIterator[CallerContext]:
    """Bind the verified request caller for the dependency's request lifetime."""
    app_state = getattr(request.app, "state", None)
    settings = getattr(app_state, "settings", None)
    incoming_trace_id = _safe_trace_id(
        request.headers.get("x-trace-id") or request.headers.get("traceparent")
    )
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
