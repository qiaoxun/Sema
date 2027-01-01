from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from semantic_layer.agent.llm_client import LLMClient
from semantic_layer.auth.context import CallerContext
from semantic_layer.auth.crypto import CredentialCipher, SecretDecryptionError
from semantic_layer.config import Settings
from semantic_layer.observability import configure_logging
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.storage.admin_audit import (
    AdminAuditStore,
    ensure_current_admin_audit_partition,
)
from semantic_layer.storage.db import MetadataDB

SettingCategory = Literal[
    "retrieval",
    "agent",
    "auth",
    "pools",
    "observability",
    "mcp",
    "boot",
]
ApplyMode = Literal["hot", "restart_required", "read_only"]
SettingValueType = Literal[
    "string",
    "nullable_string",
    "int",
    "float",
    "bool",
    "string_list",
    "secret",
    "enum",
]

SYSTEM_SETTINGS_CHANNEL = "system_settings_updated"
SYSTEM_SETTINGS_TARGET = "system_settings"
SYSTEM_SETTINGS_AUDIT_ACTION = "system_settings_update"
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """Declarative metadata for a single configuration field in Settings."""

    key: str
    category: SettingCategory
    value_type: SettingValueType
    apply_mode: ApplyMode
    description: str
    secret: bool = False
    editable: bool = True
    options: tuple[str, ...] = ()
    min_value: float | None = None
    max_value: float | None = None


def _spec(
    key: str,
    category: SettingCategory,
    value_type: SettingValueType,
    apply_mode: ApplyMode,
    description: str,
    *,
    secret: bool = False,
    editable: bool | None = None,
    options: tuple[str, ...] = (),
    min_value: float | None = None,
    max_value: float | None = None,
) -> SettingSpec:
    resolved_editable = (apply_mode != "read_only") if editable is None else editable
    return SettingSpec(
        key=key,
        category=category,
        value_type=value_type,
        apply_mode=apply_mode,
        description=description,
        secret=secret,
        editable=resolved_editable,
        options=options,
        min_value=min_value,
        max_value=max_value,
    )


SETTING_SPECS: tuple[SettingSpec, ...] = (
    # Retrieval & Embeddings (hot)
    _spec(
        "embed_base_url",
        "retrieval",
        "string",
        "hot",
        "OpenAI-compatible embedding API base URL (must use http:// or https://).",
    ),
    _spec(
        "embed_model",
        "retrieval",
        "string",
        "hot",
        "Embedding model identifier sent in /embeddings requests.",
    ),
    _spec(
        "embed_api_key",
        "retrieval",
        "secret",
        "hot",
        "Optional Bearer API key for the embedding service (encrypted at rest, write-only).",
        secret=True,
        editable=True,
    ),
    _spec(
        "embed_dim",
        "retrieval",
        "int",
        "hot",
        "Expected embedding vector dimensionality.",
        min_value=64,
        max_value=4096,
    ),
    _spec(
        "embed_timeout_ms",
        "retrieval",
        "int",
        "hot",
        "HTTP request timeout in milliseconds for query/publish embedding calls.",
        min_value=50,
    ),
    _spec(
        "embed_circuit_fail_threshold",
        "retrieval",
        "int",
        "hot",
        "Consecutive embedding failures before opening the circuit breaker.",
        min_value=1,
    ),
    _spec(
        "embed_circuit_reset_sec",
        "retrieval",
        "int",
        "hot",
        "Cooldown seconds before probing an open embedding circuit breaker.",
        min_value=5,
    ),
    _spec(
        "embed_cache_maxsize",
        "retrieval",
        "int",
        "hot",
        "Maximum cached query embeddings stored in memory.",
        min_value=1,
    ),
    _spec(
        "embed_cache_ttl_sec",
        "retrieval",
        "int",
        "hot",
        "Time-to-live in seconds for cached query embeddings.",
        min_value=1,
    ),
    _spec(
        "search_w_vec",
        "retrieval",
        "float",
        "hot",
        "Hybrid search Reciprocal Rank Fusion weight for vector similarity.",
        min_value=0.0,
        max_value=1.0,
    ),
    _spec(
        "search_w_bm25",
        "retrieval",
        "float",
        "hot",
        "Hybrid search Reciprocal Rank Fusion weight for lexical BM25 + trigram matches.",
        min_value=0.0,
        max_value=1.0,
    ),
    # Built-in Agent (hot) — dark until llm_base_url and llm_model are both set
    _spec(
        "llm_base_url",
        "agent",
        "nullable_string",
        "hot",
        "OpenAI-compatible chat API base URL; leave unset to keep the built-in agent disabled.",
    ),
    _spec(
        "llm_model",
        "agent",
        "nullable_string",
        "hot",
        "Chat model identifier sent in /chat/completions requests (must support tool calling).",
    ),
    _spec(
        "llm_api_key",
        "agent",
        "secret",
        "hot",
        "Optional Bearer API key for the chat LLM service (encrypted at rest, write-only).",
        secret=True,
        editable=True,
    ),
    _spec(
        "llm_timeout_ms",
        "agent",
        "int",
        "hot",
        "HTTP request timeout in milliseconds for each LLM completion.",
        min_value=100,
    ),
    _spec(
        "llm_max_tokens",
        "agent",
        "int",
        "hot",
        "Maximum completion tokens per LLM turn.",
        min_value=1,
        max_value=32768,
    ),
    _spec(
        "llm_temperature",
        "agent",
        "float",
        "hot",
        "Sampling temperature for LLM completions.",
        min_value=0.0,
        max_value=2.0,
    ),
    _spec(
        "llm_circuit_fail_threshold",
        "agent",
        "int",
        "hot",
        "Consecutive LLM failures before opening the circuit breaker.",
        min_value=1,
    ),
    _spec(
        "llm_circuit_reset_sec",
        "agent",
        "int",
        "hot",
        "Cooldown seconds before probing an open LLM circuit breaker.",
        min_value=5,
    ),
    _spec(
        "agent_max_turns",
        "agent",
        "int",
        "hot",
        "Maximum LLM turns (one tool call each) per agent run.",
        min_value=1,
        max_value=50,
    ),
    _spec(
        "agent_max_retries_per_tool",
        "agent",
        "int",
        "hot",
        "Maximum consecutive retries of the same failing tool before the run stops.",
        min_value=0,
        max_value=10,
    ),
    _spec(
        "agent_deadline_sec",
        "agent",
        "float",
        "hot",
        "Wall-clock deadline in seconds for one agent run.",
        min_value=0.1,
        max_value=600.0,
    ),
    _spec(
        "agent_rate_limit_max_runs",
        "agent",
        "int",
        "hot",
        "Agent runs allowed per caller within the rate-limit window.",
        min_value=1,
    ),
    _spec(
        "agent_rate_limit_window_sec",
        "agent",
        "int",
        "hot",
        "Rate-limit window in seconds for agent runs per caller.",
        min_value=1,
    ),
    _spec(
        "agent_tool_result_row_cap",
        "agent",
        "int",
        "hot",
        "Maximum rows of a tool result fed back to the LLM (clients always receive the full result).",
        min_value=1,
        max_value=500,
    ),
    _spec(
        "agent_conversation_context_turns",
        "agent",
        "int",
        "hot",
        "Most recent stored turns replayed to the model as context when a run continues a conversation.",
        min_value=1,
        max_value=20,
    ),
    _spec(
        "agent_conversation_max_per_user",
        "agent",
        "int",
        "hot",
        "Conversations kept per user; creating one beyond the cap deletes the oldest (turns included).",
        min_value=1,
        max_value=1000,
    ),
    # Auth & RBAC (hot)
    _spec(
        "login_token_ttl_sec",
        "auth",
        "int",
        "hot",
        "Lifetime in seconds for local password login JWT tokens.",
        min_value=60,
        max_value=604800,
    ),
    _spec(
        "login_rate_limit_max_attempts",
        "auth",
        "int",
        "hot",
        "Maximum login attempts allowed per client IP window before 429 throttling.",
        min_value=1,
    ),
    _spec(
        "login_rate_limit_window_sec",
        "auth",
        "int",
        "hot",
        "Token bucket refill window in seconds for login throttling.",
        min_value=1,
    ),
    _spec(
        "hmac_timestamp_skew_sec",
        "auth",
        "float",
        "hot",
        "Maximum allowed clock skew in seconds for gateway HMAC authentication headers.",
        min_value=0.1,
    ),
    _spec(
        "trusted_proxy_ips",
        "auth",
        "string_list",
        "hot",
        "Trusted reverse-proxy IP addresses or CIDRs honored for X-Forwarded-For / X-Real-IP.",
    ),
    _spec(
        "jwt_issuer",
        "auth",
        "nullable_string",
        "hot",
        "Expected JWT 'iss' claim when issuer verification is enabled.",
    ),
    _spec(
        "jwt_audience",
        "auth",
        "nullable_string",
        "hot",
        "Expected JWT 'aud' claim when audience verification is enabled.",
    ),
    _spec(
        "admin_roles",
        "auth",
        "string_list",
        "hot",
        "Role names granted tenant-scoped administrative console access.",
    ),
    _spec(
        "platform_admin_roles",
        "auth",
        "string_list",
        "hot",
        "Role names granted global platform administration across tenants and system settings.",
    ),
    _spec(
        "tenant_delegable_roles",
        "auth",
        "string_list",
        "hot",
        "Roles that tenant admins are permitted to assign to tenant users.",
    ),
    _spec(
        "protected_user_roles",
        "auth",
        "string_list",
        "hot",
        "Privileged roles protected by mandatory audit reason and escalation checks.",
    ),
    _spec(
        "hide_sql_roles",
        "auth",
        "string_list",
        "hot",
        "Roles for which compiled SQL is redacted in query responses, errors, and audit views.",
    ),
    _spec(
        "unbounded_scan_roles",
        "auth",
        "string_list",
        "hot",
        "Roles permitted to bypass mandatory partition filter range limits.",
    ),
    _spec(
        "exploratory_query_roles",
        "auth",
        "string_list",
        "hot",
        "Roles permitted to execute unverified exploratory aggregation queries.",
    ),
    # Query & Pools (mixed hot + restart_required)
    _spec(
        "strict_readonly_check",
        "pools",
        "bool",
        "hot",
        "Verify warehouse credentials are strictly read-only before executing queries.",
    ),
    _spec(
        "meta_db_min_pool_size",
        "pools",
        "int",
        "restart_required",
        "Minimum PostgreSQL metadata connection pool size.",
        min_value=1,
    ),
    _spec(
        "meta_db_max_pool_size",
        "pools",
        "int",
        "restart_required",
        "Maximum PostgreSQL metadata connection pool size.",
        min_value=2,
    ),
    _spec(
        "warehouse_pool_min_size",
        "pools",
        "int",
        "restart_required",
        "Minimum per-datasource warehouse connection pool size.",
        min_value=0,
    ),
    _spec(
        "warehouse_pool_max_size",
        "pools",
        "int",
        "restart_required",
        "Maximum per-datasource warehouse connection pool size.",
        min_value=1,
    ),
    _spec(
        "warehouse_acquire_timeout_sec",
        "pools",
        "float",
        "restart_required",
        "Seconds to wait for an available warehouse pool connection before failing.",
        min_value=0.1,
    ),
    _spec(
        "cpu_threadpool_workers",
        "pools",
        "int",
        "restart_required",
        "Worker threads reserved for CPU-bound SQLGlot compilation, join planning, and tokenization.",
        min_value=2,
        max_value=128,
    ),
    _spec(
        "ir_cache_channel",
        "pools",
        "string",
        "restart_required",
        "PostgreSQL LISTEN/NOTIFY channel used to synchronize published Domain IR caches.",
    ),
    _spec(
        "ir_cache_poll_interval_sec",
        "pools",
        "int",
        "restart_required",
        "Fallback reconciliation polling interval in seconds for published Domain IR caches.",
        min_value=5,
    ),
    # Audit & Observability
    _spec(
        "log_level",
        "observability",
        "enum",
        "hot",
        "Minimum structured log level for structlog output.",
        options=_LOG_LEVELS,
    ),
    _spec(
        "audit_retention_days",
        "observability",
        "int",
        "hot",
        "Retention window in days for query execution audit partitions.",
        min_value=1,
    ),
    _spec(
        "admin_audit_retention_days",
        "observability",
        "int",
        "hot",
        "Retention window in days for admin governance audit queries and partition cleanup.",
        min_value=1,
    ),
    _spec(
        "audit_queue_maxsize",
        "observability",
        "int",
        "restart_required",
        "In-memory async queue capacity for query audit log events.",
        min_value=1,
    ),
    _spec(
        "audit_batch_size",
        "observability",
        "int",
        "restart_required",
        "Maximum query audit log events written per PostgreSQL batch flush.",
        min_value=1,
    ),
    _spec(
        "audit_flush_interval_sec",
        "observability",
        "float",
        "restart_required",
        "Maximum interval in seconds between async query audit flushes.",
        min_value=0.1,
    ),
    _spec(
        "otel_service_name",
        "observability",
        "string",
        "restart_required",
        "OpenTelemetry service.name resource attribute.",
    ),
    _spec(
        "otel_exporter_otlp_endpoint",
        "observability",
        "nullable_string",
        "restart_required",
        "Optional OTLP/HTTP trace exporter endpoint URL.",
    ),
    # MCP & CORS (restart_required)
    _spec(
        "cors_allowed_origins",
        "mcp",
        "string_list",
        "restart_required",
        "Allowed CORS browser origins for the REST API.",
    ),
    _spec(
        "mcp_stateless_http",
        "mcp",
        "bool",
        "restart_required",
        "Serve /mcp Streamable HTTP without sticky in-memory MCP sessions.",
    ),
    _spec(
        "mcp_allowed_hosts",
        "mcp",
        "string_list",
        "restart_required",
        "Host header allowlist enforced by MCP DNS-rebinding protection.",
    ),
    _spec(
        "mcp_allowed_origins",
        "mcp",
        "string_list",
        "restart_required",
        "Origin header allowlist enforced by MCP transport security.",
    ),
    # Boot & Secrets (read_only)
    _spec(
        "app_name",
        "boot",
        "string",
        "read_only",
        "FastAPI application title bound at startup.",
    ),
    _spec(
        "host",
        "boot",
        "string",
        "read_only",
        "Bind host interface configured via SL_HOST.",
    ),
    _spec(
        "port",
        "boot",
        "int",
        "read_only",
        "Listening HTTP port configured via SL_PORT.",
    ),
    _spec(
        "auto_migrate",
        "boot",
        "bool",
        "read_only",
        "Automatically apply pending SQL migrations on startup.",
    ),
    _spec(
        "development_mode",
        "boot",
        "bool",
        "read_only",
        "Allow development-only defaults such as the built-in bootstrap admin password.",
    ),
    _spec(
        "meta_db_dsn",
        "boot",
        "secret",
        "read_only",
        "PostgreSQL + pgvector metadata store connection DSN (secret masked).",
        secret=True,
    ),
    _spec(
        "master_key",
        "boot",
        "secret",
        "read_only",
        "Primary AES-256-GCM master encryption key (secret masked).",
        secret=True,
    ),
    _spec(
        "master_key_id",
        "boot",
        "string",
        "read_only",
        "Active master key identifier for newly encrypted credentials.",
    ),
    _spec(
        "master_keys_json",
        "boot",
        "secret",
        "read_only",
        "Optional JSON key ring mapping older key IDs to AES-256 keys (secret masked).",
        secret=True,
    ),
    _spec(
        "jwt_secret",
        "boot",
        "secret",
        "read_only",
        "HS256 JWT signing secret (secret masked).",
        secret=True,
    ),
    _spec(
        "jwt_public_key",
        "boot",
        "nullable_string",
        "read_only",
        "Asymmetric JWT verification public key / JWKS configured at boot.",
    ),
    _spec(
        "jwt_algorithms",
        "boot",
        "string_list",
        "read_only",
        "Allowed JWT verification algorithms.",
    ),
    _spec(
        "hmac_secret",
        "boot",
        "secret",
        "read_only",
        "Gateway HMAC-SHA256 verification secret (secret masked).",
        secret=True,
    ),
    _spec(
        "bootstrap_admin_username",
        "boot",
        "nullable_string",
        "read_only",
        "Bootstrap administrator account seeded when users table initializes.",
    ),
    _spec(
        "bootstrap_admin_password",
        "boot",
        "secret",
        "read_only",
        "Bootstrap administrator initial password (secret masked).",
        secret=True,
    ),
    _spec(
        "bootstrap_admin_tenant_id",
        "boot",
        "string",
        "read_only",
        "Default tenant assigned to the bootstrap administrator account.",
    ),
    _spec(
        "bootstrap_admin_roles",
        "boot",
        "string_list",
        "read_only",
        "Initial roles seeded for the bootstrap administrator account.",
    ),
)

SETTING_SPEC_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SETTING_SPECS}
EDITABLE_SETTING_KEYS: frozenset[str] = frozenset(
    spec.key for spec in SETTING_SPECS if spec.editable
)
RESTART_REQUIRED_KEYS: frozenset[str] = frozenset(
    spec.key for spec in SETTING_SPECS if spec.apply_mode == "restart_required"
)
SECRET_SETTING_KEYS: frozenset[str] = frozenset(
    spec.key for spec in SETTING_SPECS if spec.secret
)
MUTABLE_SECRET_KEYS: frozenset[str] = frozenset(
    spec.key for spec in SETTING_SPECS if spec.secret and spec.editable
)


class SystemSettingsError(Exception):
    """Base error raised by SystemSettingsStore with HTTP error metadata."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        http_status: int,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.http_status = http_status
        self.details = details or {}


class SystemSettingsVersionConflictError(SystemSettingsError):
    """Raised when optimistic concurrency version does not match stored row."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        super().__init__(
            "System settings were modified by another administrator; reload and try again.",
            error_code="VERSION_CONFLICT",
            http_status=409,
            details={
                "expected_version": expected_version,
                "actual_version": actual_version,
            },
        )


class SystemSettingsValidationError(SystemSettingsError):
    """Raised when submitted settings fail safety, self-lockout, or schema checks."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "INVALID_SYSTEM_SETTINGS",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=422,
            details=details,
        )


class SystemSettingsItem(BaseModel):
    """Serialized metadata and effective state for one configuration key."""

    model_config = ConfigDict(frozen=True)

    key: str
    category: SettingCategory
    value_type: SettingValueType
    apply_mode: ApplyMode
    description: str
    secret: bool
    editable: bool
    value: Any = None
    env_default: Any = None
    configured: bool = False
    modified: bool = False
    restart_pending: bool = False
    options: list[str] = Field(default_factory=list)
    min_value: float | None = None
    max_value: float | None = None


class SystemSettingsSnapshot(BaseModel):
    """Full platform settings view returned by GET and PUT endpoints."""

    model_config = ConfigDict(frozen=True)

    version: int
    updated_at: datetime | None = None
    updated_by: str | None = None
    pending_restart_keys: list[str] = Field(default_factory=list)
    items: list[SystemSettingsItem] = Field(default_factory=list)


_logger = logging.getLogger(__name__)


def _serialize_public_value(spec: SettingSpec, settings: Settings) -> tuple[Any, bool]:
    raw = getattr(settings, spec.key)
    if spec.secret:
        if isinstance(raw, SecretStr):
            configured = bool(raw.get_secret_value().strip())
        else:
            configured = raw is not None and bool(str(raw).strip())
        return None, configured
    if isinstance(raw, tuple):
        return list(raw), True
    if isinstance(raw, list):
        return list(raw), True
    if raw is None:
        return None, False
    if isinstance(raw, str):
        return raw, bool(raw)
    return raw, True


def _serialize_raw_settings_dict(settings: Settings) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key in Settings.model_fields:
        value = getattr(settings, key)
        if isinstance(value, SecretStr):
            data[key] = value.get_secret_value()
        elif isinstance(value, (tuple, list)):
            data[key] = list(value)
        else:
            data[key] = value
    return data


def _coerce_override_value(spec: SettingSpec, value: Any) -> Any:
    if spec.value_type == "bool":
        if not isinstance(value, bool):
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be a boolean"
            )
        return value
    if spec.value_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be an integer"
            )
        return value
    if spec.value_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be a number"
            )
        return float(value)
    if spec.value_type == "string":
        if not isinstance(value, str) or not value.strip():
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be a non-empty string"
            )
        return value.strip()
    if spec.value_type == "nullable_string":
        if value is None:
            return None
        if not isinstance(value, str):
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be a string or null"
            )
        cleaned = value.strip()
        return cleaned or None
    if spec.value_type == "enum":
        if not isinstance(value, str):
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be a string"
            )
        normalized = value.strip().upper()
        if spec.options and normalized not in spec.options:
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be one of: {', '.join(spec.options)}"
            )
        return normalized
    if spec.value_type == "string_list":
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise SystemSettingsValidationError(
                f"Setting '{spec.key}' must be a list of strings"
            )
        items = [item.strip() for item in value if item.strip()]
        field_annotation = Settings.model_fields[spec.key].annotation
        # Preserve list vs tuple expectation cleanly via Settings.model_validate; return list here
        _ = field_annotation
        return items
    raise SystemSettingsValidationError(f"Unsupported setting type for '{spec.key}'")


def _validate_http_url(key: str, url: str) -> None:
    if not url.lower().startswith(("http://", "https://")):
        raise SystemSettingsValidationError(
            f"Setting '{key}' must start with http:// or https://"
        )


def _validate_candidate_settings(
    candidate: Settings,
    *,
    caller: CallerContext | None,
) -> None:
    if not candidate.admin_roles:
        raise SystemSettingsValidationError(
            "admin_roles cannot be empty",
            error_code="EMPTY_ROLE_LIST",
        )
    if not candidate.platform_admin_roles:
        raise SystemSettingsValidationError(
            "platform_admin_roles cannot be empty",
            error_code="EMPTY_ROLE_LIST",
        )
    if caller is not None and not (set(caller.roles) & set(candidate.platform_admin_roles)):
        raise SystemSettingsValidationError(
            "Cannot remove your own active platform administrator role from platform_admin_roles.",
            error_code="SELF_LOCKOUT_FORBIDDEN",
        )
    if candidate.search_w_vec + candidate.search_w_bm25 <= 0:
        raise SystemSettingsValidationError(
            "Combined search weights (search_w_vec + search_w_bm25) must be greater than 0.",
            error_code="INVALID_SEARCH_WEIGHTS",
        )
    if candidate.meta_db_min_pool_size > candidate.meta_db_max_pool_size:
        raise SystemSettingsValidationError(
            "meta_db_min_pool_size must be <= meta_db_max_pool_size.",
            error_code="INVALID_POOL_BOUNDS",
        )
    if candidate.warehouse_pool_min_size > candidate.warehouse_pool_max_size:
        raise SystemSettingsValidationError(
            "warehouse_pool_min_size must be <= warehouse_pool_max_size.",
            error_code="INVALID_POOL_BOUNDS",
        )
    _validate_http_url("embed_base_url", candidate.embed_base_url)
    if candidate.llm_base_url is not None:
        _validate_http_url("llm_base_url", candidate.llm_base_url)
    if candidate.otel_exporter_otlp_endpoint is not None:
        _validate_http_url(
            "otel_exporter_otlp_endpoint", candidate.otel_exporter_otlp_endpoint
        )


def _audit_snapshot(settings: Settings) -> dict[str, Any]:
    """Return a secret-redacted dict representation safe for admin_audit_events."""
    snapshot: dict[str, Any] = {}
    for spec in SETTING_SPECS:
        val, configured = _serialize_public_value(spec, settings)
        if spec.secret:
            snapshot[spec.key] = "[configured]" if configured else None
        else:
            snapshot[spec.key] = val
    return snapshot


def build_settings_snapshot(
    *,
    env_settings: Settings,
    effective_settings: Settings,
    boot_settings: Settings,
    overrides: Mapping[str, Any],
    encrypted_secrets: Mapping[str, Any],
    version: int,
    updated_at: datetime | None,
    updated_by: str | None,
) -> SystemSettingsSnapshot:
    """Build the API view comparing env defaults, effective values, and startup boot state."""
    items: list[SystemSettingsItem] = []
    pending_restart_keys: list[str] = []

    for spec in SETTING_SPECS:
        val, configured = _serialize_public_value(spec, effective_settings)
        env_val, _ = _serialize_public_value(spec, env_settings)
        if spec.secret:
            modified = spec.key in encrypted_secrets
        else:
            modified = spec.key in overrides

        restart_pending = False
        if spec.apply_mode == "restart_required":
            restart_pending = getattr(effective_settings, spec.key) != getattr(
                boot_settings, spec.key
            )
            if restart_pending:
                pending_restart_keys.append(spec.key)

        items.append(
            SystemSettingsItem(
                key=spec.key,
                category=spec.category,
                value_type=spec.value_type,
                apply_mode=spec.apply_mode,
                description=spec.description,
                secret=spec.secret,
                editable=spec.editable,
                value=val,
                env_default=env_val,
                configured=configured,
                modified=modified,
                restart_pending=restart_pending,
                options=list(spec.options),
                min_value=spec.min_value,
                max_value=spec.max_value,
            )
        )

    return SystemSettingsSnapshot(
        version=version,
        updated_at=updated_at,
        updated_by=updated_by,
        pending_restart_keys=pending_restart_keys,
        items=items,
    )


def apply_runtime_settings(app_state: Any, updated_settings: Settings) -> None:
    """Hot-apply runtime-safe settings across mounted services in app.state."""
    if app_state is None:
        return

    app_state.settings = updated_settings
    mcp_app = getattr(app_state, "mcp_app", None)
    if mcp_app is not None and hasattr(mcp_app, "settings"):
        mcp_app.settings = updated_settings

    configure_logging(updated_settings.log_level)

    embedding_client = EmbeddingClient.from_settings(updated_settings)
    if hasattr(app_state, "embedding_client"):
        app_state.embedding_client = embedding_client

    agent_service = getattr(app_state, "agent_service", None)
    if agent_service is not None and hasattr(agent_service, "update_runtime_config"):
        agent_service.update_runtime_config(
            embedding_client=embedding_client,
            w_vec=updated_settings.search_w_vec,
            w_bm25=updated_settings.search_w_bm25,
            strict_readonly=updated_settings.strict_readonly_check,
        )

    model_publisher = getattr(app_state, "model_publisher", None)
    if model_publisher is not None and hasattr(
        model_publisher, "update_embedding_client"
    ):
        model_publisher.update_embedding_client(embedding_client)

    pool_manager = getattr(app_state, "pool_manager", None)
    if pool_manager is not None and hasattr(pool_manager, "strict_readonly"):
        pool_manager.strict_readonly = updated_settings.strict_readonly_check

    login_rate_limiter = getattr(app_state, "login_rate_limiter", None)
    if login_rate_limiter is not None and hasattr(login_rate_limiter, "update_limits"):
        login_rate_limiter.update_limits(
            capacity=updated_settings.login_rate_limit_max_attempts,
            refill_per_sec=(
                updated_settings.login_rate_limit_max_attempts
                / updated_settings.login_rate_limit_window_sec
            ),
        )

    admin_audit_store = getattr(app_state, "admin_audit_store", None)
    if admin_audit_store is not None and hasattr(
        admin_audit_store, "update_retention_days"
    ):
        admin_audit_store.update_retention_days(updated_settings.admin_audit_retention_days)

    agent_runner = getattr(app_state, "agent_runner", None)
    if agent_runner is not None and hasattr(agent_runner, "update_runtime_config"):
        agent_runner.update_runtime_config(
            llm_client=LLMClient.from_settings(updated_settings),
            max_turns=updated_settings.agent_max_turns,
            max_retries_per_tool=updated_settings.agent_max_retries_per_tool,
            deadline_sec=updated_settings.agent_deadline_sec,
            tool_result_row_cap=updated_settings.agent_tool_result_row_cap,
            rate_limit_max_runs=updated_settings.agent_rate_limit_max_runs,
            rate_limit_window_sec=updated_settings.agent_rate_limit_window_sec,
            conversation_context_turns=updated_settings.agent_conversation_context_turns,
        )


class SystemSettingsStore:
    """PostgreSQL store for global system settings overrides + encrypted secrets."""

    def __init__(self, meta_db: MetadataDB, cipher: CredentialCipher) -> None:
        self._db = meta_db
        self._cipher = cipher

    def _decrypt_secrets(
        self, encrypted_secrets: Mapping[str, Any]
    ) -> dict[str, str | None]:
        decrypted: dict[str, str | None] = {}
        for key, entry in encrypted_secrets.items():
            if key not in MUTABLE_SECRET_KEYS or not isinstance(entry, Mapping):
                continue
            if entry.get("cleared") is True:
                decrypted[key] = None
                continue
            ciphertext_b64 = entry.get("ciphertext_b64")
            kid = entry.get("kid")
            if isinstance(ciphertext_b64, str) and isinstance(kid, str):
                try:
                    raw_ct = base64.b64decode(ciphertext_b64.encode("ascii"))
                    plaintext = self._cipher.decrypt_secret(
                        raw_ct, kid, f"system_settings:{key}"
                    ).decode("utf-8")
                    decrypted[key] = plaintext
                except (SecretDecryptionError, ValueError, UnicodeDecodeError) as exc:
                    _logger.warning(
                        "system_settings_secret_decrypt_failed",
                        extra={"setting_key": key, "error_type": type(exc).__name__},
                    )
        return decrypted

    def _encrypt_secret_entry(self, key: str, plaintext: str) -> dict[str, Any]:
        ciphertext, kid = self._cipher.encrypt_secret(
            plaintext, f"system_settings:{key}"
        )
        return {
            "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
            "kid": kid,
        }

    def _merge_settings(
        self,
        env_settings: Settings,
        overrides: Mapping[str, Any],
        encrypted_secrets: Mapping[str, Any],
    ) -> Settings:
        merged = _serialize_raw_settings_dict(env_settings)
        for key, value in overrides.items():
            if key in EDITABLE_SETTING_KEYS and key not in SECRET_SETTING_KEYS:
                merged[key] = value
        for key, value in self._decrypt_secrets(encrypted_secrets).items():
            merged[key] = value
        return Settings.model_validate(merged)

    async def _fetch_row(
        self, cur: Any, *, for_update: bool = False
    ) -> tuple[dict[str, Any], dict[str, Any], int, datetime | None, str | None]:
        await cur.execute(
            "INSERT INTO system_settings (id, overrides, encrypted_secrets, version, updated_by) "
            "VALUES (1, '{}'::jsonb, '{}'::jsonb, 1, 'bootstrap') "
            "ON CONFLICT (id) DO NOTHING"
        )
        lock = " FOR UPDATE" if for_update else ""
        await cur.execute(
            "SELECT overrides, encrypted_secrets, version, updated_at, updated_by "
            f"FROM system_settings WHERE id = 1{lock}"
        )
        row = await cur.fetchone()
        if row is None:
            return {}, {}, 1, None, None
        overrides = dict(row[0]) if isinstance(row[0], Mapping) else {}
        encrypted_secrets = dict(row[1]) if isinstance(row[1], Mapping) else {}
        return overrides, encrypted_secrets, int(row[2]), row[3], row[4]

    async def load_effective_settings(
        self, env_settings: Settings
    ) -> tuple[Settings, int, dict[str, Any], dict[str, Any], datetime | None, str | None]:
        """Load persisted overrides merged over environment settings."""
        pool = getattr(self._db, "pool", None)
        if pool is None:
            return env_settings, 1, {}, {}, None, None
        async with pool.connection() as conn, conn.cursor() as cur:
            overrides, encrypted_secrets, version, updated_at, updated_by = (
                await self._fetch_row(cur)
            )
        try:
            effective = self._merge_settings(env_settings, overrides, encrypted_secrets)
        except ValidationError as exc:
            _logger.warning(
                "system_settings_invalid_stored_overrides",
                extra={"error_type": type(exc).__name__},
            )
            return env_settings, version, {}, {}, updated_at, updated_by
        return effective, version, overrides, encrypted_secrets, updated_at, updated_by

    async def get_snapshot(
        self, *, env_settings: Settings, boot_settings: Settings
    ) -> SystemSettingsSnapshot:
        """Return the full read/write settings view for the admin UI."""
        (
            effective,
            version,
            overrides,
            encrypted_secrets,
            updated_at,
            updated_by,
        ) = await self.load_effective_settings(env_settings)
        return build_settings_snapshot(
            env_settings=env_settings,
            effective_settings=effective,
            boot_settings=boot_settings,
            overrides=overrides,
            encrypted_secrets=encrypted_secrets,
            version=version,
            updated_at=updated_at,
            updated_by=updated_by,
        )

    async def update(
        self,
        *,
        expected_version: int,
        updates: Mapping[str, Any],
        reset_keys: list[str] | tuple[str, ...],
        secret_updates: Mapping[str, str | None],
        reason: str,
        caller: CallerContext,
        env_settings: Settings,
        boot_settings: Settings,
    ) -> tuple[SystemSettingsSnapshot, Settings]:
        """Atomically validate, persist, audit, and notify updated system settings."""
        cleaned_reason = reason.strip()
        if not 10 <= len(cleaned_reason) <= 500:
            raise SystemSettingsValidationError(
                "A reason between 10 and 500 characters is required.",
                error_code="REASON_REQUIRED",
            )

        for key in updates:
            if key not in SETTING_SPEC_BY_KEY:
                raise SystemSettingsValidationError(
                    f"Unknown setting '{key}'",
                    error_code="UNKNOWN_SETTING",
                )
            spec = SETTING_SPEC_BY_KEY[key]
            if not spec.editable:
                raise SystemSettingsValidationError(
                    f"Setting '{key}' is read-only and must be configured via environment variables.",
                    error_code="READ_ONLY_SETTING",
                )
            if spec.secret:
                raise SystemSettingsValidationError(
                    f"Secret setting '{key}' must be updated via secret_updates.",
                    error_code="SECRET_FIELD_INVALID",
                )

        for key in secret_updates:
            if key not in MUTABLE_SECRET_KEYS:
                raise SystemSettingsValidationError(
                    f"Secret setting '{key}' cannot be modified from the console.",
                    error_code="READ_ONLY_SETTING",
                )

        for key in reset_keys:
            if key not in EDITABLE_SETTING_KEYS:
                raise SystemSettingsValidationError(
                    f"Setting '{key}' cannot be reset from the console.",
                    error_code="READ_ONLY_SETTING",
                )

        await ensure_current_admin_audit_partition(self._db)

        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                (
                    current_overrides,
                    current_secrets,
                    current_version,
                    _,
                    _,
                ) = await self._fetch_row(cur, for_update=True)
                if current_version != expected_version:
                    raise SystemSettingsVersionConflictError(
                        expected_version, current_version
                    )

                before_settings = self._merge_settings(
                    env_settings, current_overrides, current_secrets
                )

                next_overrides = dict(current_overrides)
                next_secrets = dict(current_secrets)

                for key in reset_keys:
                    next_overrides.pop(key, None)
                    next_secrets.pop(key, None)

                for key, raw_value in updates.items():
                    if key in reset_keys:
                        continue
                    spec = SETTING_SPEC_BY_KEY[key]
                    next_overrides[key] = _coerce_override_value(spec, raw_value)

                for key, raw_secret in secret_updates.items():
                    if key in reset_keys:
                        continue
                    if raw_secret is None or not raw_secret.strip():
                        next_secrets[key] = {"cleared": True}
                    else:
                        next_secrets[key] = self._encrypt_secret_entry(
                            key, raw_secret.strip()
                        )

                try:
                    candidate = self._merge_settings(
                        env_settings, next_overrides, next_secrets
                    )
                except ValidationError as exc:
                    raise SystemSettingsValidationError(
                        f"Settings validation failed: {exc.errors()[0].get('msg', 'invalid value')}",
                        error_code="INVALID_SYSTEM_SETTINGS",
                    ) from exc

                _validate_candidate_settings(candidate, caller=caller)

                # Drop overrides whose value is identical to env_default when resetting cleanly is not requested?
                # No — keep explicit overrides unless explicitly reset, unless they match? Keeping explicit overrides
                # preserves admin intent even if env var changes later unless reset_keys was used.

                before_audit = _audit_snapshot(before_settings)
                after_audit = _audit_snapshot(candidate)
                changed_before = {
                    k: before_audit[k]
                    for k in before_audit
                    if before_audit[k] != after_audit[k]
                    or k in reset_keys
                    or k in secret_updates
                }
                changed_after = {
                    k: after_audit[k]
                    for k in changed_before
                }

                await cur.execute(
                    "UPDATE system_settings "
                    "SET overrides = %s::jsonb, encrypted_secrets = %s::jsonb, "
                    "version = version + 1, updated_at = now(), updated_by = %s "
                    "WHERE id = 1 "
                    "RETURNING version, updated_at, updated_by",
                    (
                        json.dumps(next_overrides, separators=(",", ":")),
                        json.dumps(next_secrets, separators=(",", ":")),
                        caller.user_id,
                    ),
                )
                updated_row = await cur.fetchone()
                new_version = int(updated_row[0])
                updated_at = updated_row[1]
                updated_by = updated_row[2]

                await AdminAuditStore.record_in_transaction(
                    cur,
                    tenant_id=caller.tenant_id,
                    actor_tenant_id=caller.tenant_id,
                    actor_user_id=caller.user_id,
                    target_user_id=None,
                    target_username=SYSTEM_SETTINGS_TARGET,
                    action=SYSTEM_SETTINGS_AUDIT_ACTION,
                    before_state=changed_before,
                    after_state=changed_after,
                    reason=cleaned_reason,
                    trace_id=caller.trace_id,
                    outcome="success",
                )
                await cur.execute(
                    "SELECT pg_notify(%s, %s)",
                    (SYSTEM_SETTINGS_CHANNEL, str(new_version)),
                )

        snapshot = build_settings_snapshot(
            env_settings=env_settings,
            effective_settings=candidate,
            boot_settings=boot_settings,
            overrides=next_overrides,
            encrypted_secrets=next_secrets,
            version=new_version,
            updated_at=updated_at,
            updated_by=updated_by,
        )
        return snapshot, candidate


class SystemSettingsSync:
    """Multi-pod listener + periodic reconciler for runtime system settings."""

    def __init__(
        self,
        *,
        store: SystemSettingsStore,
        env_settings: Settings,
        listen_dsn: str,
        on_update: Callable[[Settings], Awaitable[None] | None],
        initial_version: int = 1,
        poll_interval_sec: int = 30,
    ) -> None:
        self._store = store
        self._env_settings = env_settings
        self._listen_dsn = listen_dsn
        self._on_update = on_update
        self._version = initial_version
        self._poll_interval_sec = max(5, poll_interval_sec)
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="system-settings-sync")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def reconcile_once(self) -> bool:
        try:
            effective, version, _, _, _, _ = await self._store.load_effective_settings(
                self._env_settings
            )
            if version != self._version:
                self._version = version
                result = self._on_update(effective)
                if asyncio.iscoroutine(result):
                    await result
                return True
        except Exception as exc:  # noqa: BLE001 — background sync must stay resilient
            _logger.warning(
                "system_settings_reconcile_failed",
                extra={"error_type": type(exc).__name__},
            )
        return False

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                async with await psycopg.AsyncConnection.connect(
                    self._listen_dsn, autocommit=True
                ) as conn:
                    await conn.execute(f"LISTEN {SYSTEM_SETTINGS_CHANNEL}")
                    while not self._stop.is_set():
                        try:
                            async with asyncio.timeout(self._poll_interval_sec):
                                async for _ in conn.notifies():
                                    await self.reconcile_once()
                                    if self._stop.is_set():
                                        break
                        except TimeoutError:
                            await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — reconnect after backoff
                _logger.warning(
                    "system_settings_listener_error",
                    extra={"error_type": type(exc).__name__},
                )
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5.0)
                except TimeoutError:
                    await self.reconcile_once()


__all__ = [
    "EDITABLE_SETTING_KEYS",
    "MUTABLE_SECRET_KEYS",
    "RESTART_REQUIRED_KEYS",
    "SECRET_SETTING_KEYS",
    "SETTING_SPECS",
    "SETTING_SPEC_BY_KEY",
    "SYSTEM_SETTINGS_AUDIT_ACTION",
    "SYSTEM_SETTINGS_CHANNEL",
    "SYSTEM_SETTINGS_TARGET",
    "ApplyMode",
    "SettingCategory",
    "SettingSpec",
    "SettingValueType",
    "SystemSettingsError",
    "SystemSettingsItem",
    "SystemSettingsSnapshot",
    "SystemSettingsStore",
    "SystemSettingsSync",
    "SystemSettingsValidationError",
    "SystemSettingsVersionConflictError",
    "apply_runtime_settings",
    "build_settings_snapshot",
]
