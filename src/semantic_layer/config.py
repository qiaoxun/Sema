from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from SL_* environment variables."""

    model_config = SettingsConfigDict(env_prefix="SL_", env_file=".env", extra="ignore")

    app_name: str = "semantic-layer"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # Internal PostgreSQL + pgvector metadata store
    meta_db_dsn: SecretStr = Field(...)
    meta_db_min_pool_size: int = Field(default=2, ge=1)
    meta_db_max_pool_size: int = Field(default=16, ge=2)

    # AES-256-GCM envelope master key (base64 32 bytes)
    master_key: SecretStr = Field(...)

    # Multi-pod IR cache synchronization
    ir_cache_channel: str = "domain_published"
    ir_cache_poll_interval_sec: int = Field(default=30, ge=5)

    # Bounded anyio threadpool for CPU-bound SQLGlot / Yen / jieba work
    cpu_threadpool_workers: int = Field(default=16, ge=2, le=128)

    # Embedding service & circuit breaker (Sec 5)
    embed_base_url: str = "http://localhost:8080/v1"
    embed_model: str = "BAAI/bge-m3"
    embed_api_key: SecretStr | None = None
    embed_timeout_ms: int = Field(default=250, ge=50)
    embed_circuit_fail_threshold: int = Field(default=5, ge=1)
    embed_circuit_reset_sec: int = Field(default=30, ge=5)

    # MCP Transport
    mcp_stateless_http: bool = True
