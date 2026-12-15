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


def test_settings_rejects_empty_db_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_META_DB_DSN", raising=False)
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    with pytest.raises(ValidationError):
        Settings()
