import pytest
from cryptography.exceptions import InvalidTag

from semantic_layer.auth.crypto import CredentialCipher, SecretDecryptionError

KEY = b"k" * 32
ROTATED_KEY = b"r" * 32
DATASOURCE_ID = "datasource-1"


def test_encrypt_decrypt_binds_datasource_id_and_returns_active_kid() -> None:
    cipher = CredentialCipher({"v1": KEY}, active_kid="v1")

    ciphertext, kid = cipher.encrypt("super-secret", DATASOURCE_ID)

    assert kid == "v1"
    assert cipher.decrypt(ciphertext, kid, DATASOURCE_ID) == b"super-secret"


def test_encrypt_uses_fresh_nonce_and_prepends_12_byte_nonce() -> None:
    cipher = CredentialCipher({"v1": KEY}, active_kid="v1")

    first, _ = cipher.encrypt(b"same-secret", DATASOURCE_ID)
    second, _ = cipher.encrypt(b"same-secret", DATASOURCE_ID)

    assert len(first) > 12
    assert first[:12] != second[:12]
    assert first != second


def test_decrypt_rejects_wrong_aad_with_invalid_tag() -> None:
    cipher = CredentialCipher({"v1": KEY}, active_kid="v1")
    ciphertext, kid = cipher.encrypt("super-secret", DATASOURCE_ID)

    with pytest.raises(InvalidTag):
        cipher.decrypt(ciphertext, kid, "another-datasource")


def test_decrypt_rejects_tampered_ciphertext_with_invalid_tag() -> None:
    cipher = CredentialCipher({"v1": KEY}, active_kid="v1")
    ciphertext, kid = cipher.encrypt("super-secret", DATASOURCE_ID)
    tampered = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])

    with pytest.raises(InvalidTag):
        cipher.decrypt(tampered, kid, DATASOURCE_ID)


def test_decrypt_selects_key_by_stored_kid_after_rotation() -> None:
    old_cipher = CredentialCipher({"v1": KEY}, active_kid="v1")
    ciphertext, kid = old_cipher.encrypt("super-secret", DATASOURCE_ID)
    rotated_cipher = CredentialCipher(
        {"v1": KEY, "v2": ROTATED_KEY}, active_kid="v2"
    )

    assert rotated_cipher.decrypt(ciphertext, kid, DATASOURCE_ID) == b"super-secret"
    assert rotated_cipher.encrypt("new-secret", DATASOURCE_ID)[1] == "v2"


def test_decrypt_unknown_kid_fails_with_secret_decryption_error() -> None:
    cipher = CredentialCipher({"v1": KEY}, active_kid="v1")
    ciphertext, _ = cipher.encrypt("super-secret", DATASOURCE_ID)

    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(ciphertext, "missing", DATASOURCE_ID)


@pytest.mark.parametrize(
    "keys",
    [{"v1": b"short"}, {"v1": b"k" * 31}, {"v1": b"k" * 33}, {}],
)
def test_constructor_rejects_invalid_keyrings(keys: dict[str, bytes]) -> None:
    with pytest.raises(ValueError):
        CredentialCipher(keys, active_kid="v1")


def test_constructor_requires_active_kid_in_keyring() -> None:
    with pytest.raises(ValueError):
        CredentialCipher({"v1": KEY}, active_kid="v2")
