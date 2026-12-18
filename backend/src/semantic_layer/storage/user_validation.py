from __future__ import annotations

import re
from collections.abc import Sequence

_IDENTIFIER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{1,62}[a-z0-9])$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9 _./:-]+$")
_COMMON_PASSWORDS = frozenset(
    {
        "password123",
        "password1234",
        "password12345",
        "qwerty123456",
        "123456789012",
        "letmein123456",
        "welcome12345",
    }
)


def normalize_username(value: str) -> str:
    username = value.strip().lower()
    if not 3 <= len(username) <= 64 or not _IDENTIFIER_RE.fullmatch(username):
        raise ValueError("username must be 3-64 lowercase letters, digits, '.', '_' or '-' with alphanumeric ends")
    return username


def normalize_tenant_id(value: str) -> str:
    tenant_id = value.strip().lower()
    if not 1 <= len(tenant_id) <= 64 or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?", tenant_id
    ):
        raise ValueError("tenant_id must be a 1-64 character lowercase identifier")
    return tenant_id


def validate_password(value: str, *, username: str | None = None) -> str:
    if not 12 <= len(value) <= 256:
        raise ValueError("password must be between 12 and 256 characters")
    folded = value.casefold()
    if folded in _COMMON_PASSWORDS:
        raise ValueError("password is too common")
    if username and normalize_username(username) in folded:
        raise ValueError("password must not contain the username")
    return value


def normalize_org_scopes(values: Sequence[str]) -> tuple[str, ...]:
    if len(values) > 100:
        raise ValueError("a user may have at most 100 organization scopes")
    scopes: list[str] = []
    for raw in values:
        value = raw.strip()
        if not value or len(value) > 128 or not _SCOPE_RE.fullmatch(value):
            raise ValueError("organization scopes must be 1-128 characters using letters, digits, spaces, '_', '-', '.', '/', or ':'")
        if value not in scopes:
            scopes.append(value)
    return tuple(scopes)
