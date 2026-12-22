import pytest
from pydantic import ValidationError

from semantic_layer.config import Settings


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://sl:sl@localhost:5432/sl_meta")
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")

    cfg = Settings()
    assert cfg.cpu_threadpool_workers >= 4
    assert cfg.ir_cache_poll_interval_sec == 30
    assert cfg.embed_timeout_ms == 250
    assert cfg.mcp_stateless_http is True
    assert cfg.mcp_allowed_hosts == [
        "localhost",
        "localhost:*",
        "127.0.0.1",
        "127.0.0.1:*",
        "[::1]",
        "[::1]:*",
    ]


def test_settings_defaults_exploratory_query_roles_to_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://sl:sl@localhost:5432/sl_meta")
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    monkeypatch.delenv("SL_EXPLORATORY_QUERY_ROLES", raising=False)

    assert Settings().exploratory_query_roles == ()


def test_settings_parses_exploratory_query_roles_from_csv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://sl:sl@localhost:5432/sl_meta")
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    monkeypatch.setenv("SL_EXPLORATORY_QUERY_ROLES", "explorer, analyst")

    assert Settings().exploratory_query_roles == ("explorer", "analyst")


def test_settings_rejects_empty_db_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_META_DB_DSN", raising=False)
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    with pytest.raises(ValidationError):
        Settings()


def test_settings_rejects_weak_hmac_and_jwt_secrets() -> None:
    with pytest.raises(ValidationError, match="hmac_secret.*32"):
        Settings(
            meta_db_dsn="postgresql://test",
            master_key="0123456789abcdef0123456789abcdef",
            hmac_secret="too-short",
        )
    with pytest.raises(ValidationError, match="jwt_secret.*32"):
        Settings(
            meta_db_dsn="postgresql://test",
            master_key="0123456789abcdef0123456789abcdef",
            jwt_secret="too-short",
        )
