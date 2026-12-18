from __future__ import annotations

import base64
import binascii
import secrets

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SALT_BYTES = 16
_KEY_LENGTH = 32

# Precomputed dummy hash used when a username does not exist so timing matches valid lookups.
_DUMMY_HASH: str | None = None


def _encode_b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode_b64(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def hash_password(
    password: str,
    *,
    n: int = _SCRYPT_N,
    r: int = _SCRYPT_R,
    p: int = _SCRYPT_P,
) -> str:
    """Hash a plaintext password using salted scrypt and return a versioned PHC-like string."""
    if not password:
        raise ValueError("Password must not be empty")
    salt = secrets.token_bytes(_SALT_BYTES)
    kdf = Scrypt(salt=salt, length=_KEY_LENGTH, n=n, r=r, p=p)
    derived = kdf.derive(password.encode("utf-8"))
    return f"scrypt${n}${r}${p}${_encode_b64(salt)}${_encode_b64(derived)}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = _decode_b64(parts[4])
        expected = _decode_b64(parts[5])
    except (ValueError, binascii.Error):
        return False
    if n <= 1 or r < 1 or p < 1 or len(salt) < 8 or len(expected) < 16:
        return False

    kdf = Scrypt(salt=salt, length=len(expected), n=n, r=r, p=p)
    try:
        kdf.verify(password.encode("utf-8"), expected)
    except InvalidKey:
        return False
    return True


def dummy_verify(password: str) -> None:
    """Run constant-cost scrypt verification when an account lookup misses."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password("semantic-layer-dummy-password")
    verify_password(password, _DUMMY_HASH)
