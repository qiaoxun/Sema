from __future__ import annotations

import os
from collections.abc import Mapping
from types import MappingProxyType

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_NONCE_SIZE = 12
_KEY_SIZE = 32


class SecretDecryptionError(Exception):
    """Raised when encrypted credentials cannot be associated with a key."""


class CredentialCipher:
    """Encrypt and decrypt datasource credentials with versioned AES-256-GCM keys."""

    def __init__(self, keys: dict[str, bytes], active_kid: str) -> None:
        if not keys or active_kid not in keys:
            raise ValueError("active_kid must identify a configured key")
        if any(not isinstance(key, bytes) or len(key) != _KEY_SIZE for key in keys.values()):
            raise ValueError("Credential cipher keys must be exactly 32 bytes")

        self._keys: Mapping[str, bytes] = MappingProxyType(dict(keys))
        self._active_kid = active_kid

    def encrypt(self, plaintext: str | bytes, datasource_id: str) -> tuple[bytes, str]:
        """Encrypt a credential and return its nonce-prefixed ciphertext and key ID."""
        plaintext_bytes = plaintext.encode("utf-8") if isinstance(plaintext, str) else plaintext
        nonce = os.urandom(_NONCE_SIZE)
        ciphertext = AESGCM(self._keys[self._active_kid]).encrypt(
            nonce, plaintext_bytes, datasource_id.encode()
        )
        return nonce + ciphertext, self._active_kid

    def decrypt(self, ciphertext: bytes, kid: str, datasource_id: str) -> bytes:
        """Decrypt a credential using the stored key ID and datasource-bound AAD."""
        try:
            key = self._keys[kid]
        except KeyError as exc:
            raise SecretDecryptionError("Unknown credential key ID") from exc
        if len(ciphertext) < _NONCE_SIZE:
            raise SecretDecryptionError("Malformed encrypted credential")

        nonce, encrypted = ciphertext[:_NONCE_SIZE], ciphertext[_NONCE_SIZE:]
        return AESGCM(key).decrypt(nonce, encrypted, datasource_id.encode())
