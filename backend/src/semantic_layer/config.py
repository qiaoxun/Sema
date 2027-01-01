import ipaddress
import json
from typing import Annotated, Any, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_DEFAULT_DEV_BOOTSTRAP_PASSWORD = "local-console-change-2026"
_DEFAULT_CORS_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
)
DEFAULT_AGENT_CONVERSATION_CONTEXT_TURNS = 6
DEFAULT_AGENT_CONVERSATION_MAX_PER_USER = 50


def parse_string_list(value: Any) -> tuple[str, ...]:
    """Parse a comma-separated string, JSON array string, or sequence of strings into a tuple."""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ()
        if stripped.startswith("["):
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError("list setting contains invalid JSON") from exc
        else:
            value = stripped.split(",")
    if isinstance(value, (tuple, list)):
        if any(not isinstance(item, str) for item in value):
            raise ValueError("list setting must contain only strings")
        return tuple(item.strip() for item in value if item.strip())
    raise ValueError("list setting must be comma-separated strings or a string list")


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
    auto_migrate: bool = False

    # AES-256-GCM envelope master key (base64 32 bytes) & optional multi-key ring
    master_key: SecretStr = Field(...)
    master_key_id: str = "v1"
    master_keys_json: SecretStr | None = None

    # Isolated warehouse connection pools
    warehouse_pool_min_size: int = Field(default=1, ge=0)
    warehouse_pool_max_size: int = Field(default=20, ge=1)
    warehouse_acquire_timeout_sec: float = Field(default=3.0, gt=0)

    # Async audit logging & retention
    audit_queue_maxsize: int = Field(default=10_000, ge=1)
    audit_batch_size: int = Field(default=500, ge=1)
    audit_flush_interval_sec: float = Field(default=2.0, gt=0)
    audit_retention_days: int = Field(default=30, ge=1)

    # OpenTelemetry tracing
    otel_service_name: str = "semantic-layer"
    otel_exporter_otlp_endpoint: str | None = None

    # Multi-pod IR cache synchronization
    ir_cache_channel: str = "domain_published"
    ir_cache_poll_interval_sec: int = Field(default=30, ge=5)

    # Bounded anyio threadpool for CPU-bound SQLGlot / Yen / jieba work
    cpu_threadpool_workers: int = Field(default=16, ge=2, le=128)

    # Embedding service & circuit breaker (Sec 5)
    embed_base_url: str = "http://localhost:8080/v1"
    embed_model: str = "BAAI/bge-m3"
    embed_api_key: SecretStr | None = None
    embed_dim: int = Field(default=1024, ge=64, le=4096)
    embed_timeout_ms: int = Field(default=250, ge=50)
    embed_circuit_fail_threshold: int = Field(default=5, ge=1)
    embed_circuit_reset_sec: int = Field(default=30, ge=5)
    embed_cache_maxsize: int = Field(default=1024, ge=1)
    embed_cache_ttl_sec: int = Field(default=300, ge=1)
    search_w_vec: float = Field(default=0.6, ge=0.0, le=1.0)
    search_w_bm25: float = Field(default=0.4, ge=0.0, le=1.0)

    # Built-in Agent: NL question -> bounded LLM tool loop -> answer.
    # The feature stays dark (AGENT_NOT_CONFIGURED) until llm_base_url and llm_model are set.
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: SecretStr | None = None
    llm_timeout_ms: int = Field(default=20_000, ge=100)
    llm_max_tokens: int = Field(default=2048, ge=1, le=32_768)
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_circuit_fail_threshold: int = Field(default=5, ge=1)
    llm_circuit_reset_sec: int = Field(default=30, ge=5)
    agent_max_turns: int = Field(default=10, ge=1, le=50)
    agent_max_retries_per_tool: int = Field(default=2, ge=0, le=10)
    agent_deadline_sec: float = Field(default=60.0, gt=0, le=600)
    agent_rate_limit_max_runs: int = Field(default=10, ge=1)
    agent_rate_limit_window_sec: int = Field(default=60, ge=1)
    agent_tool_result_row_cap: int = Field(default=50, ge=1, le=500)
    agent_conversation_context_turns: int = Field(
        default=DEFAULT_AGENT_CONVERSATION_CONTEXT_TURNS, ge=1, le=20
    )
    agent_conversation_max_per_user: int = Field(
        default=DEFAULT_AGENT_CONVERSATION_MAX_PER_USER, ge=1, le=1000
    )

    # Authentication
    jwt_secret: SecretStr | None = None
    jwt_public_key: str | None = None
    jwt_algorithms: tuple[str, ...] = ("HS256",)
    hmac_secret: SecretStr | None = None
    hmac_timestamp_skew_sec: float = Field(default=60.0, gt=0)
    trusted_proxy_ips: Annotated[tuple[str, ...], NoDecode] = ()
    unbounded_scan_roles: Annotated[tuple[str, ...], NoDecode] = ()
    exploratory_query_roles: Annotated[tuple[str, ...], NoDecode] = ()
    hide_sql_roles: Annotated[tuple[str, ...], NoDecode] = ()
    admin_roles: Annotated[tuple[str, ...], NoDecode] = ("admin", "semantic_admin")
    platform_admin_roles: Annotated[tuple[str, ...], NoDecode] = ("platform_admin",)
    jwt_issuer: str | None = None
    jwt_audience: str | None = None
    login_token_ttl_sec: int = Field(default=28_800, ge=60, le=604_800)
    login_rate_limit_max_attempts: int = Field(default=10, ge=1)
    login_rate_limit_window_sec: int = Field(default=60, ge=1)
    development_mode: bool = False
    admin_audit_retention_days: int = Field(default=365, ge=1)
    tenant_delegable_roles: Annotated[
        tuple[str, ...], NoDecode
    ] = ("viewer", "analyst", "auditor", "admin", "semantic_admin")
    protected_user_roles: Annotated[tuple[str, ...], NoDecode] = ("platform_admin",)
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: SecretStr | None = None
    bootstrap_admin_tenant_id: str = "default"
    bootstrap_admin_roles: Annotated[tuple[str, ...], NoDecode] = ("admin", "platform_admin")
    strict_readonly_check: bool = True

    cors_allowed_origins: Annotated[tuple[str, ...], NoDecode] = _DEFAULT_CORS_ALLOWED_ORIGINS

    @field_validator(
        "trusted_proxy_ips",
        "unbounded_scan_roles",
        "exploratory_query_roles",
        "hide_sql_roles",
        "admin_roles",
        "platform_admin_roles",
        "bootstrap_admin_roles",
        "tenant_delegable_roles",
        "protected_user_roles",
        "cors_allowed_origins",
        mode="before",
    )
    @classmethod
    def parse_role_list(cls, value: Any) -> tuple[str, ...]:
        return parse_string_list(value)

    @field_validator("trusted_proxy_ips")
    @classmethod
    def validate_trusted_proxy_ips(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        try:
            return tuple(str(ipaddress.ip_network(item, strict=False)) for item in value)
        except ValueError as exc:
            raise ValueError("trusted_proxy_ips must contain valid IP addresses or CIDRs") from exc

    @field_validator("bootstrap_admin_username", mode="before")
    @classmethod
    def normalize_bootstrap_username(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("bootstrap_admin_password", mode="before")
    @classmethod
    def normalize_bootstrap_password(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, SecretStr):
            raw = value.get_secret_value()
        else:
            raw = str(value)
        return value if raw.strip() else None

    @field_validator("llm_base_url", "llm_model", "llm_api_key", mode="before")
    @classmethod
    def normalize_llm_optional(cls, value: Any) -> Any:
        """Treat blank LLM settings as unset so the agent stays dark until configured."""
        if value is None:
            return None
        if isinstance(value, SecretStr):
            return value if value.get_secret_value().strip() else None
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="after")
    def validate_llm_configuration(self) -> Self:
        base_url = self.llm_base_url
        model = self.llm_model
        if (base_url is None) != (model is None):
            raise ValueError("configure both llm_base_url and llm_model, or neither")
        if base_url is not None and not base_url.lower().startswith(("http://", "https://")):
            raise ValueError("llm_base_url must start with http:// or https://")
        return self

    @model_validator(mode="after")
    def validate_bootstrap_admin(self) -> Self:
        has_username = self.bootstrap_admin_username is not None
        has_password = self.bootstrap_admin_password is not None
        if has_username != has_password:
            raise ValueError(
                "configure both bootstrap_admin_username and bootstrap_admin_password"
            )
        if has_username and not self.bootstrap_admin_tenant_id.strip():
            raise ValueError("bootstrap_admin_tenant_id must not be empty")
        if (
            not self.development_mode
            and self.bootstrap_admin_password is not None
            and self.bootstrap_admin_password.get_secret_value() == _DEFAULT_DEV_BOOTSTRAP_PASSWORD
        ):
            raise ValueError("the built-in development bootstrap password requires development_mode")
        return self

    @model_validator(mode="after")
    def validate_jwt_configuration(self) -> Self:
        supported = {
            "HS256", "RS256", "RS384", "RS512", "PS256", "PS384", "PS512",
            "ES256", "ES384", "ES512", "EdDSA",
        }
        if not self.jwt_algorithms or any(algorithm not in supported for algorithm in self.jwt_algorithms):
            raise ValueError("jwt_algorithms must contain only supported JWT algorithms")
        if len(set(self.jwt_algorithms)) != len(self.jwt_algorithms):
            raise ValueError("jwt_algorithms must not contain duplicates")
        secret = self.jwt_secret.get_secret_value() if self.jwt_secret else None
        public_key = self.jwt_public_key.strip() if self.jwt_public_key else None
        hmac_secret = self.hmac_secret.get_secret_value() if self.hmac_secret else None
        if secret is not None and not secret.strip():
            raise ValueError("jwt_secret must not be empty")
        if secret is not None and len(secret.encode("utf-8")) < 32:
            raise ValueError("jwt_secret must contain at least 32 UTF-8 bytes for HS256")
        if public_key is not None and not public_key:
            raise ValueError("jwt_public_key must not be empty")
        if hmac_secret is not None and not hmac_secret.strip():
            raise ValueError("hmac_secret must not be empty")
        if hmac_secret is not None and len(hmac_secret.encode("utf-8")) < 32:
            raise ValueError("hmac_secret must contain at least 32 UTF-8 bytes for HMAC-SHA256")
        if secret is not None and public_key is not None:
            raise ValueError("configure only one of jwt_secret or jwt_public_key")
        if secret is not None and any(algorithm != "HS256" for algorithm in self.jwt_algorithms):
            raise ValueError("jwt_secret requires HS256")
        if public_key is not None and any(algorithm == "HS256" for algorithm in self.jwt_algorithms):
            raise ValueError("jwt_public_key requires asymmetric JWT algorithms")
        return self

    # MCP Transport
    mcp_stateless_http: bool = True
    mcp_allowed_hosts: list[str] = Field(
        default_factory=lambda: [
            "localhost",
            "localhost:*",
            "127.0.0.1",
            "127.0.0.1:*",
            "[::1]",
            "[::1]:*",
        ]
    )
    mcp_allowed_origins: list[str] = Field(default_factory=list)


class _TransportSettings(BaseSettings):
    """Load only transport settings without validating application secrets."""

    model_config = SettingsConfigDict(env_prefix="SL_", env_file=".env", extra="ignore")

    mcp_stateless_http: bool = True
    mcp_allowed_hosts: list[str] = Field(
        default_factory=lambda: [
            "localhost",
            "localhost:*",
            "127.0.0.1",
            "127.0.0.1:*",
            "[::1]",
            "[::1]:*",
        ]
    )
    mcp_allowed_origins: list[str] = Field(default_factory=list)
    cors_allowed_origins: Annotated[tuple[str, ...], NoDecode] = _DEFAULT_CORS_ALLOWED_ORIGINS

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: Any) -> tuple[str, ...]:
        return parse_string_list(value)


def resolve_mcp_transport_settings() -> tuple[list[str], list[str]]:
    """Resolve MCP transport security settings from environment and .env."""
    transport_settings = _TransportSettings()
    return (
        list(transport_settings.mcp_allowed_hosts),
        list(transport_settings.mcp_allowed_origins),
    )


def resolve_mcp_stateless_http() -> bool:
    """Resolve the MCP stateless HTTP setting without validating app secrets."""
    return _TransportSettings().mcp_stateless_http


def resolve_cors_allowed_origins() -> tuple[str, ...]:
    """Resolve CORS allowed origins without validating app secrets."""
    return _TransportSettings().cors_allowed_origins
