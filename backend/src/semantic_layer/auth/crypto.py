from __future__ import annotations

import base64
import binascii
import json
import os
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:
    from semantic_layer.config import Settings

_NONCE_SIZE = 12
_KEY_SIZE = 32


def _decode_key_b64(raw: str, *, label: str) -> bytes:
    """Decode a base64-encoded 32-byte AES-256 key, raising ValueError if invalid."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty base64 string")
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{label} is not valid base64") from exc
    if len(key) != _KEY_SIZE:
        raise ValueError(f"{label} must decode to exactly {_KEY_SIZE} bytes")
    return key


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

    @property
    def active_kid(self) -> str:
        """Return the key ID used for newly encrypted credentials."""
        return self._active_kid

    @classmethod
    def from_settings(cls, settings: Settings) -> CredentialCipher:
        """Construct a multi-key CredentialCipher from application Settings."""
        active_kid = settings.master_key_id.strip()
        if not active_kid:
            raise ValueError("master_key_id must not be empty")

        primary_key = _decode_key_b64(
            settings.master_key.get_secret_value(),
            label="master_key",
        )
        keys: dict[str, bytes] = {active_kid: primary_key}

        if settings.master_keys_json is not None:
            raw_json = settings.master_keys_json.get_secret_value()
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValueError("master_keys_json must be valid JSON") from exc
            if not isinstance(parsed, dict):
                raise ValueError("master_keys_json must be a JSON object mapping kid to key")
            for kid, b64_key in parsed.items():
                if not isinstance(kid, str) or not kid.strip():
                    raise ValueError("master_keys_json keys must be non-empty strings")
                keys[kid.strip()] = _decode_key_b64(b64_key, label=f"master_keys_json[{kid!r}]")

        return cls(keys, active_kid=active_kid)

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

    def encrypt_secret(self, plaintext: str | bytes, datasource_id: str) -> tuple[bytes, str]:
        """Alias for encrypt()."""
        return self.encrypt(plaintext, datasource_id)

    def decrypt_secret(self, ciphertext: bytes, kid: str, datasource_id: str) -> bytes:
        """Alias for decrypt()."""
        return self.decrypt(ciphertext, kid, datasource_id)
