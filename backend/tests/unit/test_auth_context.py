import hashlib
import hmac
import json
import time

import jwt
import pytest
from fastapi import HTTPException

from semantic_layer.auth.context import (
    AuthError,
    CallerContext,
    caller_context_scope,
    context_from_pinned_identity,
    get_current_caller,
    require_roles,
    reset_current_caller,
    set_current_caller,
    verify_hmac_headers,
    verify_jwt_token,
)
from semantic_layer.config import Settings

JWT_SECRET = "j" * 32
HMAC_SECRET = "h" * 32


def settings(**overrides: object) -> Settings:
    return Settings(
        meta_db_dsn="postgresql://test",
        master_key="0123456789abcdef0123456789abcdef",
        **overrides,
    )


def hmac_headers(claims: dict[str, object], timestamp: str, secret: str = HMAC_SECRET) -> dict[str, str]:
    raw_json = json.dumps(claims, separators=(",", ":"), ensure_ascii=False)
    signature = hmac.new(
        secret.encode("utf-8"), f"{timestamp}.{raw_json}".encode(), hashlib.sha256
    ).hexdigest()
    return {
        "X-SL-Auth-Context": raw_json,
        "X-SL-Signature": signature,
        "X-SL-Timestamp": timestamp,
    }


def test_jwt_context_maps_claims_and_derives_capabilities() -> None:
    config = settings(
        jwt_secret=JWT_SECRET,
        unbounded_scan_roles=("admin",),
        hide_sql_roles=("auditor",),
    )
    token = jwt.encode(
        {
            "tenant_id": "tenant-1",
            "sub": "user-1",
            "roles": ["admin", "auditor"],
            "org_scopes": ["finance"],
            "exp": int(time.time()) + 300,
            "allow_unbounded_partition_scan": False,
            "can_view_compiled_sql": True,
        },
        JWT_SECRET,
        algorithm="HS256",
    )

    context = verify_jwt_token(token, config)

    assert context == CallerContext(
        tenant_id="tenant-1",
        user_id="user-1",
        roles=("admin", "auditor"),
        org_scopes=("finance",),
        allow_unbounded_partition_scan=True,
        can_view_compiled_sql=False,
        trace_id=context.trace_id,
    )
    assert context.trace_id.startswith("tr_")


@pytest.mark.parametrize(
    ("issuer", "audience"),
    [("wrong-issuer", "expected-audience"), ("expected-issuer", "wrong-audience")],
)
def test_jwt_rejects_wrong_issuer_and_audience(issuer: str, audience: str) -> None:
    config = settings(jwt_secret=JWT_SECRET, jwt_issuer="expected-issuer", jwt_audience="expected-audience")
    token = jwt.encode(
        {
            "tenant_id": "tenant-1",
            "sub": "user-1",
            "exp": int(time.time()) + 300,
            "iss": issuer,
            "aud": audience,
        },
        JWT_SECRET,
        algorithm="HS256",
    )

    with pytest.raises(AuthError, match="Invalid bearer token"):
        verify_jwt_token(token, config)


def test_hmac_context_rejects_non_finite_timestamp() -> None:
    config = settings(hmac_secret=HMAC_SECRET)
    claims = {"tenant_id": "tenant-1", "sub": "user-1", "exp": time.time() + 300}
    headers = hmac_headers(claims, "nan")

    with pytest.raises(AuthError, match="timestamp"):
        verify_hmac_headers(headers, config)


def test_hmac_context_uses_raw_json_and_has_trace_id() -> None:
    config = settings(hmac_secret=HMAC_SECRET)
    timestamp = str(time.time())
    raw_json = '{"tenant_id":"tenant-1","sub":"user-1","exp":' + str(time.time() + 300) + '}'
    signature = hmac.new(
        HMAC_SECRET.encode(), f"{timestamp}.{raw_json}".encode(), hashlib.sha256
    ).hexdigest()

    context = verify_hmac_headers(
        {"X-SL-Auth-Context": raw_json, "X-SL-Signature": signature, "X-SL-Timestamp": timestamp},
        config,
    )

    assert context.tenant_id == "tenant-1"
    assert context.trace_id.startswith("tr_")


def test_hmac_context_accepts_base64_json_payload() -> None:
    import base64

    config = settings(hmac_secret=HMAC_SECRET)
    timestamp = str(time.time())
    claims_json = json.dumps(
        {"tenant_id": "tenant-b64", "sub": "user-b64", "exp": time.time() + 300},
        separators=(",", ":"),
    ).encode("utf-8")
    encoded_b64 = base64.b64encode(claims_json).decode("ascii")
    signature = hmac.new(
        HMAC_SECRET.encode(), f"{timestamp}.{encoded_b64}".encode(), hashlib.sha256
    ).hexdigest()

    context = verify_hmac_headers(
        {"X-SL-Auth-Context": encoded_b64, "X-SL-Signature": signature, "X-SL-Timestamp": timestamp},
        config,
    )

    assert context.tenant_id == "tenant-b64"
    assert context.user_id == "user-b64"


def test_hmac_requires_unexpired_exp_claim() -> None:
    config = settings(hmac_secret=HMAC_SECRET)
    timestamp = "1000"
    missing_exp = hmac_headers({"tenant_id": "tenant-1", "sub": "user-1"}, timestamp)
    expired = hmac_headers({"tenant_id": "tenant-1", "sub": "user-1", "exp": 999}, timestamp)

    with pytest.raises(AuthError, match="expiration"):
        verify_hmac_headers(missing_exp, config, now=1000)
    with pytest.raises(AuthError, match="Expired HMAC auth context"):
        verify_hmac_headers(expired, config, now=1000)


def test_require_roles_distinguishes_unauthenticated_and_forbidden() -> None:
    @require_roles("admin")
    def protected() -> str:
        return "ok"

    token = set_current_caller(None)
    try:
        with pytest.raises(HTTPException) as unauthenticated:
            protected()
        assert unauthenticated.value.status_code == 401
    finally:
        reset_current_caller(token)

    token = set_current_caller(
        CallerContext(tenant_id="t", user_id="u", roles=("viewer",), trace_id="tr_test")
    )
    try:
        with pytest.raises(HTTPException) as forbidden:
            protected()
        assert forbidden.value.status_code == 403
        assert get_current_caller() is not None
    finally:
        reset_current_caller(token)


def test_jwt_audience_claim_is_ignored_when_audience_is_unconfigured() -> None:
    config = settings(jwt_secret=JWT_SECRET)
    token = jwt.encode(
        {"tenant_id": "tenant-1", "sub": "user-1", "exp": int(time.time()) + 300, "aud": "some-service"},
        JWT_SECRET,
        algorithm="HS256",
    )
    assert verify_jwt_token(token, config).user_id == "user-1"


def test_hmac_accepts_urlsafe_base64_and_rejects_wrong_digest_length() -> None:
    config = settings(hmac_secret=HMAC_SECRET)
    claims = {"tenant_id": "tenant-1", "sub": "user-1", "exp": 1300}
    timestamp = "1000"
    raw_json = json.dumps(claims, separators=(",", ":"), ensure_ascii=False)
    digest = hmac.new(
        HMAC_SECRET.encode("utf-8"), f"{timestamp}.{raw_json}".encode(), hashlib.sha256
    ).digest()
    import base64

    headers = {
        "X-SL-Auth-Context": raw_json,
        "X-SL-Signature": base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="),
        "X-SL-Timestamp": timestamp,
    }
    assert verify_hmac_headers(headers, config, now=1000).tenant_id == "tenant-1"
    headers["X-SL-Signature"] = base64.urlsafe_b64encode(digest[:-1]).decode("ascii")
    with pytest.raises(AuthError, match="Invalid HMAC signature"):
        verify_hmac_headers(headers, config, now=1000)


def test_ed25519_pem_key_verifies_when_eddsa_is_configured() -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_key = Ed25519PrivateKey.generate()
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    config = settings(jwt_public_key=public_pem, jwt_algorithms=("EdDSA",))
    token = jwt.encode(
        {"tenant_id": "tenant-1", "sub": "user-1", "exp": int(time.time()) + 300},
        private_key,
        algorithm="EdDSA",
    )

    assert verify_jwt_token(token, config).tenant_id == "tenant-1"


def test_context_scope_without_pinned_identity_preserves_request_context() -> None:
    outer = CallerContext(tenant_id="outer", user_id="user", trace_id="tr_outer")
    token = set_current_caller(outer)
    try:
        with caller_context_scope(None):
            assert get_current_caller() == outer
        assert get_current_caller() == outer
    finally:
        reset_current_caller(token)


def test_context_scope_restores_request_context_after_pinned_identity() -> None:
    outer = CallerContext(tenant_id="outer", user_id="user", trace_id="tr_outer")
    token = set_current_caller(outer)
    try:
        with caller_context_scope(
            CallerContext(tenant_id="inner", user_id="user", trace_id="tr_inner")
        ):
            assert get_current_caller().tenant_id == "inner"
        assert get_current_caller() == outer
    finally:
        reset_current_caller(token)


def test_exploratory_query_capability_is_derived_from_verified_roles() -> None:
    config = settings(
        jwt_secret=JWT_SECRET,
        hmac_secret=HMAC_SECRET,
        exploratory_query_roles=("explorer",),
    )
    jwt_token = jwt.encode(
        {
            "tenant_id": "tenant-1",
            "sub": "jwt-user",
            "roles": ["explorer"],
            "can_execute_exploratory_query": False,
            "exp": int(time.time()) + 300,
        },
        JWT_SECRET,
        algorithm="HS256",
    )
    hmac_context = {
        "tenant_id": "tenant-1",
        "sub": "hmac-user",
        "roles": ["viewer"],
        "auth_type": "local",
        "user_uuid": "00000000-0000-0000-0000-000000000001",
        "auth_version": 1,
        "can_execute_exploratory_query": True,
        "exp": time.time() + 300,
    }

    jwt_caller = verify_jwt_token(jwt_token, config)
    hmac_caller = verify_hmac_headers(hmac_headers(hmac_context, str(time.time())), config)
    pinned_caller = context_from_pinned_identity(
        "tenant-1", "stdio-user", ("explorer",), (), config
    )

    assert jwt_caller.can_execute_exploratory_query is True
    assert hmac_caller.can_execute_exploratory_query is False
    assert pinned_caller.can_execute_exploratory_query is True


def test_empty_exploratory_query_roles_grants_no_capability() -> None:
    config = settings(jwt_secret=JWT_SECRET)
    token = jwt.encode(
        {
            "tenant_id": "tenant-1",
            "sub": "user-1",
            "roles": ["explorer"],
            "can_execute_exploratory_query": True,
            "exp": int(time.time()) + 300,
        },
        JWT_SECRET,
        algorithm="HS256",
    )

    assert verify_jwt_token(token, config).can_execute_exploratory_query is False
