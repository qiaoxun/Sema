from __future__ import annotations

import csv
import io
import json
import time
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.auth.admin import (
    assert_tenant_access,
    is_platform_admin,
    require_admin_caller,
    require_platform_admin_caller,
)
from semantic_layer.auth.context import (
    AuthError,
    CallerContext,
    issue_access_token,
    require_caller_context,
)
from semantic_layer.config import Settings
from semantic_layer.domain.promoter import PromotionPreview, synthesize_promotion
from semantic_layer.execution.drivers._common import maybe_await
from semantic_layer.execution.executor import ReadOnlyViolation
from semantic_layer.execution.pool_manager import (
    ConnectionTestResult,
    DatasourceNotFoundError,
    test_datasource_connection,
)
from semantic_layer.retrieval.embeddings import EmbeddingClient, EmbeddingError
from semantic_layer.service.agent_service import AuditStatus
from semantic_layer.storage.admin_audit import AdminAuditPage, AdminAuditStore
from semantic_layer.storage.audit import AuditQueryFilter, AuditQueryPage
from semantic_layer.storage.crawler import StoredTableSnapshot
from semantic_layer.storage.datasources import (
    DatasourceCreateInput,
    DatasourcePublic,
    DatasourceRecord,
    DatasourceUpdateInput,
)
from semantic_layer.storage.drift import DriftReport, build_drift_report
from semantic_layer.storage.mcp_tokens import (
    MCP_TOKEN_EXPIRY_TTL_SEC,
    McpTokenAlreadyRevokedError,
    McpTokenExpiryPreset,
    McpTokenForbiddenError,
    McpTokenNotFoundError,
    McpTokenPage,
    McpTokenPublic,
    McpTokenStore,
    build_token_hint,
    normalize_roles,
    normalize_subject,
    normalize_token_name,
)
from semantic_layer.storage.publisher import (
    DomainNotFoundError,
    DomainSummary,
    DomainTenantForbiddenError,
    ModelDraftResult,
    ModelVersionDetail,
    ModelVersionDiff,
    ModelVersionSummary,
    PublishDatasourceNotFoundError,
    PublishError,
    PublishResult,
    PublishValidationError,
    VersionNotFoundError,
)
from semantic_layer.storage.system_settings import (
    SYSTEM_SETTINGS_AUDIT_ACTION,
    SYSTEM_SETTINGS_TARGET,
    SystemSettingsError,
    SystemSettingsSnapshot,
    SystemSettingsStore,
    apply_runtime_settings,
)
from semantic_layer.storage.user_management import (
    DuplicateUsernameError,
    LastAdminError,
    UserManagementStore,
    UserNotFoundError,
    UserVersionConflictError,
)
from semantic_layer.storage.user_validation import (
    normalize_org_scopes,
    normalize_tenant_id,
)
from semantic_layer.storage.users import UserPublic

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


class ConnectionTestResponse(BaseModel):
    """Serialized connectivity and read-only privilege check result."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    latency_ms: float
    read_only: bool
    grants: list[str]
    error: str | None = None

    @classmethod
    def from_result(cls, result: ConnectionTestResult) -> ConnectionTestResponse:
        return cls(
            ok=result.ok,
            latency_ms=result.latency_ms,
            read_only=result.read_only,
            grants=list(result.grants),
            error=result.error,
        )


class CrawlDatasourceRequest(BaseModel):
    """Payload for triggering a batched physical schema crawl."""

    model_config = ConfigDict(extra="forbid")

    schemas: list[str] = Field(min_length=1)


class ModelBundleValidateRequest(BaseModel):
    """Payload for dry-run static model validation."""

    model_config = ConfigDict(extra="forbid")

    files: dict[str, str] = Field(min_length=1)


class ModelPublishRequest(BaseModel):
    """Payload for synchronous transactional domain model publishing."""

    model_config = ConfigDict(extra="forbid")

    files: dict[str, str] = Field(min_length=1)
    tenant_id: str | None = None
    datasource_id: UUID | None = None


class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    tenant_id: str | None = None
    confirm_new_tenant: bool = False
    roles: list[str] = Field(default_factory=lambda: ["analyst"])
    org_scopes: list[str] = Field(default_factory=list)
    reason: str | None = Field(default=None, max_length=500)


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    roles: list[str] | None = None
    org_scopes: list[str] | None = None
    tenant_id: str | None = None
    confirm_new_tenant: bool = False
    is_active: bool | None = None
    reason: str | None = Field(default=None, max_length=500)


class UserPasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    password: str = Field(min_length=1, max_length=256)
    reason: str = Field(min_length=10, max_length=500)


class UserRevokeSessionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    reason: str = Field(min_length=10, max_length=500)


class UserPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[UserPublic]
    total: int
    limit: int
    offset: int


class TenantListResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[str]


def _require_service(request: Request, attr: str, label: str) -> Any:
    service = getattr(request.app.state, attr, None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error_code": "SERVICE_UNAVAILABLE",
                "message": f"{label} is not configured",
            },
        )
    return service


async def _get_datasource_or_404(
    datasource_store: Any, datasource_id: UUID
) -> DatasourceRecord:
    record = await datasource_store.get_by_id(datasource_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DATASOURCE_NOT_FOUND",
                "message": f"Datasource '{datasource_id}' not found",
            },
        )
    return record


async def _refresh_ir_cache_best_effort(request: Request, domain: str) -> None:
    ir_cache = getattr(request.app.state, "ir_cache", None)
    if ir_cache is None:
        return
    try:
        refresh = getattr(ir_cache, "refresh", None)
        if callable(refresh):
            await maybe_await(refresh())
            return
        reconcile = getattr(ir_cache, "reconcile_once", None)
        if callable(reconcile):
            await maybe_await(reconcile())
    except Exception as exc:  # noqa: BLE001 — publish must succeed even if cache refresh fails
        logger.warning(
            "ir_cache_refresh_failed",
            domain=domain,
            error_type=type(exc).__name__,
        )


@router.get("/ping")
async def admin_ping(
    caller: Annotated[CallerContext, Depends(require_caller_context)],
) -> dict[str, str]:
    """Scaffold liveness check for the admin control-plane router (Spec 05/06)."""
    return {"status": "ok", "scope": "admin"}


@router.post(
    "/datasources",
    response_model=DatasourcePublic,
    status_code=status.HTTP_201_CREATED,
)
async def create_datasource(
    payload: DatasourceCreateInput,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> DatasourcePublic:
    """Create a warehouse datasource with AES-256-GCM encrypted credentials (FR-101)."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")

    if is_platform_admin(caller, settings):
        effective_tenant_id = payload.tenant_id
    else:
        if payload.tenant_id is not None and payload.tenant_id != caller.tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "TENANT_FORBIDDEN",
                    "message": "Cannot create datasource for another tenant",
                },
            )
        effective_tenant_id = caller.tenant_id

    record = await datasource_store.create(payload, tenant_id=effective_tenant_id)
    return record.to_public()


@router.get("/datasources", response_model=list[DatasourcePublic])
async def list_datasources(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> list[DatasourcePublic]:
    """List datasources visible to the caller's tenant (or all for platform admins)."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")

    if is_platform_admin(caller, settings):
        records = await datasource_store.list()
    else:
        records = await datasource_store.list(tenant_id=caller.tenant_id)
    return [record.to_public() for record in records]


@router.put("/datasources/{datasource_id}", response_model=DatasourcePublic)
async def update_datasource(
    datasource_id: UUID,
    payload: DatasourceUpdateInput,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> DatasourcePublic:
    """Update a datasource configuration and invalidate any pooled connections."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")

    existing = await _get_datasource_or_404(datasource_store, datasource_id)
    assert_tenant_access(caller, existing.tenant_id, settings=settings)

    if (
        not is_platform_admin(caller, settings)
        and "tenant_id" in payload.model_fields_set
        and payload.tenant_id != caller.tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "TENANT_FORBIDDEN",
                "message": "Cannot reassign datasource to another tenant",
            },
        )

    updated = await datasource_store.update(datasource_id, payload)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DATASOURCE_NOT_FOUND",
                "message": f"Datasource '{datasource_id}' not found",
            },
        )

    pool_manager = getattr(request.app.state, "pool_manager", None)
    if pool_manager is not None:
        if existing.name != updated.name:
            await pool_manager.invalidate(existing.name)
        await pool_manager.invalidate(updated.name)

    return updated.to_public()


@router.delete("/datasources/{datasource_id}")
async def delete_datasource(
    datasource_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> dict[str, Any]:
    """Delete a datasource and drain/invalidate its cached warehouse pool."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")

    existing = await _get_datasource_or_404(datasource_store, datasource_id)
    assert_tenant_access(caller, existing.tenant_id, settings=settings)

    deleted = await datasource_store.delete(datasource_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DATASOURCE_NOT_FOUND",
                "message": f"Datasource '{datasource_id}' not found",
            },
        )

    pool_manager = getattr(request.app.state, "pool_manager", None)
    if pool_manager is not None:
        await pool_manager.invalidate(existing.name)

    return {"deleted": True, "id": str(datasource_id), "name": existing.name}


@router.post("/datasources/{datasource_id}/test", response_model=ConnectionTestResponse)
async def test_datasource(
    datasource_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> ConnectionTestResponse:
    """Run a <=5s connectivity and strict read-only privilege check for a datasource."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")
    pool_manager = _require_service(request, "pool_manager", "Datasource pool manager")

    record = await _get_datasource_or_404(datasource_store, datasource_id)
    assert_tenant_access(caller, record.tenant_id, settings=settings)

    password = datasource_store.decrypt_password(record)
    try:
        result = await test_datasource_connection(
            record,
            pool_manager=pool_manager,
            store=datasource_store,
            password=password,
            timeout_sec=5.0,
        )
    except ReadOnlyViolation as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error_code": "WAREHOUSE_READONLY_VIOLATION",
                "message": str(exc),
            },
        ) from exc
    except DatasourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DATASOURCE_NOT_FOUND",
                "message": str(exc),
            },
        ) from exc
    except Exception as exc:  # sanitize warehouse driver/timeout failures
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error_code": "WAREHOUSE_CONNECTION_ERROR",
                "message": "Warehouse connectivity probe failed",
                "error_type": type(exc).__name__,
            },
        ) from exc

    return ConnectionTestResponse.from_result(result)


@router.post("/datasources/{datasource_id}/crawl")
async def crawl_datasource(
    datasource_id: UUID,
    payload: CrawlDatasourceRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> dict[str, Any]:
    """Trigger batched FR-102 schema metadata crawl into schema_snapshots."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")
    schema_crawler = _require_service(request, "schema_crawler", "Schema crawler")

    record = await _get_datasource_or_404(datasource_store, datasource_id)
    assert_tenant_access(caller, record.tenant_id, settings=settings)

    clean_schemas = [s.strip() for s in payload.schemas if isinstance(s, str) and s.strip()]
    if not clean_schemas:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error_code": "INVALID_SCHEMAS",
                "message": "schemas must be a non-empty list",
            },
        )

    try:
        return await schema_crawler.crawl(record.name, clean_schemas)
    except DatasourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DATASOURCE_NOT_FOUND",
                "message": str(exc),
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error_code": "INVALID_CRAWL_REQUEST",
                "message": str(exc),
            },
        ) from exc


@router.get(
    "/datasources/{datasource_id}/snapshots",
    response_model=list[StoredTableSnapshot],
)
async def list_datasource_snapshots(
    datasource_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    schema_name: str | None = None,
) -> list[StoredTableSnapshot]:
    """List persisted crawled table snapshots for a datasource."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")
    schema_crawler = _require_service(request, "schema_crawler", "Schema crawler")

    record = await _get_datasource_or_404(datasource_store, datasource_id)
    assert_tenant_access(caller, record.tenant_id, settings=settings)

    return await schema_crawler.list_snapshots(datasource_id, schema_name=schema_name)


@router.get("/models", response_model=list[DomainSummary])
async def list_models(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> list[DomainSummary]:
    """List semantic domains visible to the caller's tenant (or all for platform admins)."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")

    if is_platform_admin(caller, settings):
        return await model_publisher.list_domains()
    return await model_publisher.list_domains(tenant_id=caller.tenant_id)


@router.get("/models/{domain}/versions", response_model=list[ModelVersionSummary])
async def list_model_versions(
    domain: str,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> list[ModelVersionSummary]:
    """List version metadata history for a semantic domain with tenant isolation."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")

    if not is_platform_admin(caller, settings):
        domains = await model_publisher.list_domains()
        matched = next((item for item in domains if item.domain == domain), None)
        if matched is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "error_code": "DOMAIN_NOT_FOUND",
                    "message": f"Domain '{domain}' was not found.",
                },
            )
        if matched.tenant_id != caller.tenant_id:
            assert_tenant_access(caller, matched.tenant_id, settings=settings)

    try:
        return await model_publisher.list_versions(domain)
    except DomainNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DOMAIN_NOT_FOUND",
                "message": str(exc),
            },
        ) from exc


@router.post("/models/{domain}/validate")
async def validate_model_bundle(
    domain: str,
    payload: ModelBundleValidateRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> dict[str, Any]:
    """Run dry-run FR-203 static validation on an in-memory YAML bundle."""
    _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    result = model_publisher.validate_bundle(payload.files)
    return result.to_dict()


@router.post("/models/{domain}/publish", response_model=PublishResult)
@router.put("/models/{domain}/publish", response_model=PublishResult)
async def publish_model(
    domain: str,
    payload: ModelPublishRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> PublishResult | JSONResponse:
    """Validate, compile IR, compute embeddings, and atomically publish a domain."""
    _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")

    if payload.tenant_id is not None and payload.tenant_id != caller.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "TENANT_FORBIDDEN",
                "message": "Cannot publish model for another tenant",
            },
        )
    effective_tenant_id = caller.tenant_id

    try:
        result = await model_publisher.publish(
            domain,
            payload.files,
            created_by=caller.user_id,
            tenant_id=effective_tenant_id,
            datasource_id=payload.datasource_id,
        )
    except PublishValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error_code": "MODEL_VALIDATION_FAILED",
                **exc.validation_result.to_dict(),
            },
        )
    except DomainTenantForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": "Domain belongs to another tenant"},
        ) from exc
    except PublishDatasourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DATASOURCE_NOT_FOUND",
                "message": str(exc),
            },
        ) from exc

    await _refresh_ir_cache_best_effort(request, domain)
    return result


@router.get("/models/{domain}/versions/{version_num}", response_model=ModelVersionDetail)
async def get_model_version(
    domain: str,
    version_num: int,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> ModelVersionDetail:
    """Fetch full YAML bundle and compiled IR for a specific domain version."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    try:
        detail = await model_publisher.get_version(domain, version_num)
    except VersionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "VERSION_NOT_FOUND", "message": str(exc)},
        ) from exc
    if detail.tenant_id is not None:
        assert_tenant_access(caller, detail.tenant_id, settings=settings)
    return detail


@router.put("/models/{domain}/draft", response_model=ModelDraftResult)
async def save_model_draft(
    domain: str,
    payload: ModelPublishRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> ModelDraftResult:
    """Save a draft model version without affecting the active published IR."""
    _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    if payload.tenant_id is not None and payload.tenant_id != caller.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": "Cannot save draft for another tenant"},
        )
    try:
        return await model_publisher.save_draft(
            domain,
            payload.files,
            created_by=caller.user_id,
            tenant_id=caller.tenant_id,
            datasource_id=payload.datasource_id,
        )
    except DomainTenantForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": str(exc)},
        ) from exc
    except PublishDatasourceNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DATASOURCE_NOT_FOUND", "message": str(exc)},
        ) from exc


class DraftPublishRequest(BaseModel):
    """Payload to validate and promote an existing draft version to published."""

    model_config = ConfigDict(extra="forbid")

    version_num: int = Field(ge=1)


@router.post("/models/{domain}/draft/publish", response_model=PublishResult)
async def publish_model_draft(
    domain: str,
    payload: DraftPublishRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> PublishResult | JSONResponse:
    """Validate and publish a stored draft version."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    try:
        detail = await model_publisher.get_version(domain, payload.version_num)
        if detail.tenant_id is not None:
            assert_tenant_access(caller, detail.tenant_id, settings=settings)
        result = await model_publisher.publish_draft(
            domain,
            payload.version_num,
            created_by=caller.user_id,
            tenant_id=detail.tenant_id or caller.tenant_id,
        )
    except VersionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "VERSION_NOT_FOUND", "message": str(exc)},
        ) from exc
    except PublishValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error_code": "MODEL_VALIDATION_FAILED", **exc.validation_result.to_dict()},
        )
    except DomainTenantForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": str(exc)},
        ) from exc
    except PublishError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "INVALID_VERSION_STATE", "message": str(exc)},
        ) from exc
    await _refresh_ir_cache_best_effort(request, domain)
    return result


@router.get("/models/{domain}/diff", response_model=ModelVersionDiff)
async def diff_model_versions(
    domain: str,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    from_version: Annotated[int, Query(alias="from", ge=1)],
    to_version: Annotated[int, Query(alias="to", ge=1)],
) -> ModelVersionDiff:
    """Compute unified YAML and structured semantic diffs between two versions."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    try:
        left = await model_publisher.get_version(domain, from_version)
        if left.tenant_id is not None:
            assert_tenant_access(caller, left.tenant_id, settings=settings)
        return await model_publisher.diff_versions(domain, from_version, to_version)
    except VersionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "VERSION_NOT_FOUND", "message": str(exc)},
        ) from exc


class ModelRollbackRequest(BaseModel):
    """Payload for rolling back a domain's active published version."""

    model_config = ConfigDict(extra="forbid")

    target_version_num: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=500)


@router.post("/models/{domain}/rollback", response_model=PublishResult)
async def rollback_model(
    domain: str,
    payload: ModelRollbackRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> PublishResult:
    """Atomically roll back a domain to an earlier published/archived version."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    try:
        detail = await model_publisher.get_version(domain, payload.target_version_num)
        if detail.tenant_id is not None:
            assert_tenant_access(caller, detail.tenant_id, settings=settings)
        result = await model_publisher.rollback(
            domain,
            payload.target_version_num,
            acted_by=caller.user_id,
            tenant_id=detail.tenant_id or caller.tenant_id,
        )
    except VersionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "VERSION_NOT_FOUND", "message": str(exc)},
        ) from exc
    except DomainTenantForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": str(exc)},
        ) from exc
    except PublishError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "INVALID_VERSION_STATE", "message": str(exc)},
        ) from exc

    await _refresh_ir_cache_best_effort(request, domain)
    admin_audit_store = getattr(request.app.state, "admin_audit_store", None)
    if admin_audit_store is not None:
        try:
            await admin_audit_store.record(
                tenant_id=detail.tenant_id or caller.tenant_id,
                actor_user_id=caller.user_id,
                action="model.rollback",
                target_id=domain,
                details={
                    "target_version_num": payload.target_version_num,
                    "reason": payload.reason,
                },
            )
        except Exception:  # noqa: BLE001 — audit best effort should not undo rollback
            logger.warning("model_rollback_audit_failed", domain=domain)
    return result


@router.get("/datasources/{datasource_id}/drift", response_model=DriftReport)
async def get_datasource_drift(
    datasource_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> DriftReport:
    """Detect schema drift between a datasource's snapshots and all domains bound to it."""
    settings: Settings = _require_service(request, "settings", "Settings")
    datasource_store = _require_service(request, "datasource_store", "Datasource store")
    schema_crawler = _require_service(request, "schema_crawler", "Schema crawler")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")

    record = await _get_datasource_or_404(datasource_store, datasource_id)
    assert_tenant_access(caller, record.tenant_id, settings=settings)

    snapshots = await schema_crawler.list_snapshots(datasource_id)
    domains = (
        await model_publisher.list_domains()
        if is_platform_admin(caller, settings)
        else await model_publisher.list_domains(tenant_id=caller.tenant_id)
    )
    domain_irs: dict[str, dict[str, Any]] = {}
    for dom in domains:
        if dom.datasource_id != datasource_id or dom.version_num is None:
            continue
        detail = await model_publisher.get_version(dom.domain, dom.version_num)
        domain_irs[dom.domain] = detail.compiled_ir
    return build_drift_report(domain_irs, snapshots)


@router.get("/models/{domain}/drift", response_model=DriftReport)
async def get_model_drift(
    domain: str,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> DriftReport:
    """Detect schema drift for a single published semantic domain."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    schema_crawler = _require_service(request, "schema_crawler", "Schema crawler")

    domains = await model_publisher.list_domains()
    matched = next((item for item in domains if item.domain == domain), None)
    if matched is None or matched.version_num is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DOMAIN_NOT_FOUND", "message": f"Published domain '{domain}' was not found."},
        )
    if matched.tenant_id is not None:
        assert_tenant_access(caller, matched.tenant_id, settings=settings)

    detail = await model_publisher.get_version(domain, matched.version_num)
    snapshots = await schema_crawler.list_snapshots(matched.datasource_id)
    return build_drift_report({domain: detail.compiled_ir}, snapshots)


@router.get("/audit/exploratory-candidates")
async def list_exploratory_candidates(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    domain_name: str | None = None,
    tenant_id: str | None = None,
    min_count: Annotated[int, Query(ge=1, le=1000)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> dict[str, Any]:
    """Cluster repeated successful exploratory queries by semantic request fingerprint."""
    settings: Settings = _require_service(request, "settings", "Settings")
    audit_query_store = _require_service(request, "audit_query_store", "Audit query store")
    items = await audit_query_store.query_exploratory_candidates(
        caller=caller,
        is_platform_admin=is_platform_admin(caller, settings),
        tenant_id=tenant_id,
        domain_name=domain_name,
        start_time=start_time,
        end_time=end_time,
        min_count=min_count,
        limit=limit,
    )
    return {"items": items, "total": len(items)}


class PromoteCandidateRequest(BaseModel):
    """Request to synthesize and optionally save a draft metric/verified query from an exploratory DSL."""

    model_config = ConfigDict(extra="forbid")

    sample_dsl: dict[str, Any]
    metric_name: str | None = None
    display_name: str | None = None
    description: str | None = None
    question: str | None = None
    include_verified_query: bool = True
    save_as_draft: bool = True


@router.post("/models/{domain}/promote-candidate")
async def promote_exploratory_candidate(
    domain: str,
    payload: PromoteCandidateRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> dict[str, Any]:
    """Generate a governed metric/verified_query YAML snippet and save as draft (never auto-publishes)."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")
    try:
        exported = await model_publisher.export_domain(domain)
    except DomainNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DOMAIN_NOT_FOUND", "message": str(exc)},
        ) from exc

    resource_tenant_id = exported.get("tenant_id")
    if resource_tenant_id is not None:
        assert_tenant_access(caller, resource_tenant_id, settings=settings)

    try:
        preview: PromotionPreview = synthesize_promotion(
            domain=domain,
            existing_files=exported["files"],
            sample_dsl=payload.sample_dsl,
            metric_name=payload.metric_name,
            display_name=payload.display_name,
            description=payload.description,
            question=payload.question,
            include_verified_query=payload.include_verified_query,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error_code": "PROMOTION_INVALID", "message": str(exc)},
        ) from exc

    draft: ModelDraftResult | None = None
    if payload.save_as_draft:
        draft = await model_publisher.save_draft(
            domain,
            preview.merged_files,
            created_by=caller.user_id,
            tenant_id=resource_tenant_id or caller.tenant_id,
        )

    return {
        "preview": preview.model_dump(mode="json"),
        "draft": draft.model_dump(mode="json") if draft is not None else None,
    }


@router.get("/models/{domain}/export")
async def export_model(
    domain: str,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> dict[str, Any]:
    """Export the canonical YAML bundle for a published domain."""
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")

    try:
        exported = await model_publisher.export_domain(domain)
    except DomainNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "DOMAIN_NOT_FOUND",
                "message": str(exc),
            },
        ) from exc

    resource_tenant_id = exported.get("tenant_id")
    if resource_tenant_id is not None:
        assert_tenant_access(caller, resource_tenant_id, settings=settings)

    return exported


@router.get("/audit/queries", response_model=AuditQueryPage)
async def list_audit_queries(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    user_id: str | None = None,
    query_status: Annotated[AuditStatus | None, Query(alias="status")] = None,
    query_id: str | None = None,
    domain_name: str | None = None,
    tenant_id: str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditQueryPage:
    """Query paginated execution audit logs with tenant isolation and SQL masking."""
    settings: Settings = _require_service(request, "settings", "Settings")
    audit_query_store = _require_service(request, "audit_query_store", "Audit query store")

    flt = AuditQueryFilter(
        tenant_id=tenant_id,
        user_id=user_id,
        status=query_status,
        query_id=query_id,
        domain_name=domain_name,
        start_time=start_time,
        end_time=end_time,
        limit=limit,
        offset=offset,
    )
    return await audit_query_store.query_logs(
        flt,
        caller=caller,
        is_platform_admin=is_platform_admin(caller, settings),
    )


def _csv_safe_cell(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    trimmed = value.lstrip(" \t\r\n")
    if value[:1] in {"\t", "\r"} or trimmed[:1] in {"=", "+", "-", "@"}:
        return "'" + value
    return value


def _user_management_store(request: Request) -> Any:
    store = getattr(request.app.state, "user_management_store", None)
    if store is None:
        meta_db = getattr(request.app.state, "meta_db", None)
        if meta_db is not None:
            store = UserManagementStore(meta_db)
            request.app.state.user_management_store = store
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "USER_STORE_UNAVAILABLE", "message": "User management is unavailable"},
        )
    return store


def _admin_audit_store(request: Request) -> Any:
    store = getattr(request.app.state, "admin_audit_store", None)
    if store is None:
        meta_db = getattr(request.app.state, "meta_db", None)
        if meta_db is not None:
            settings: Settings = _require_service(request, "settings", "Settings")
            store = AdminAuditStore(
                meta_db, retention_days=settings.admin_audit_retention_days
            )
            request.app.state.admin_audit_store = store
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": "ADMIN_AUDIT_UNAVAILABLE", "message": "Admin audit is unavailable"},
        )
    return store


async def _published_protected_roles(store: Any) -> set[str]:
    loader = getattr(store, "list_protected_roles", None)
    return await loader() if callable(loader) else set()


def _validate_role_grants(
    requested_roles: list[str],
    existing_roles: tuple[str, ...],
    caller: CallerContext,
    settings: Settings,
    protected_roles: set[str] | None = None,
) -> None:
    protected = set(protected_roles or ())
    protected.update(settings.protected_user_roles)
    protected.update(settings.platform_admin_roles)
    protected.update(settings.unbounded_scan_roles)
    if is_platform_admin(caller, settings):
        return
    additions = set(requested_roles) - set(existing_roles)
    forbidden = {
        role for role in additions
        if role not in settings.tenant_delegable_roles or role in protected
    }
    if forbidden:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "ROLE_GRANT_FORBIDDEN", "message": "Cannot grant protected or non-delegable role"},
        )


def _raise_user_store_error(exc: Exception) -> None:
    if isinstance(exc, UserNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "USER_NOT_FOUND", "message": "User not found"},
        ) from exc
    if isinstance(exc, UserVersionConflictError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USER_VERSION_CONFLICT", "message": "User changed; reload before retrying"},
        ) from exc
    if isinstance(exc, LastAdminError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "LAST_ADMIN_REQUIRED", "message": str(exc)},
        ) from exc
    if isinstance(exc, DuplicateUsernameError):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USERNAME_EXISTS", "message": "Username is already in use"},
        ) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "INVALID_USER_CHANGE", "message": str(exc)},
        ) from exc
    raise exc


@router.get("/users", response_model=UserPage)
async def list_users(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    q: Annotated[str | None, Query(max_length=128)] = None,
    tenant_id: Annotated[str | None, Query(max_length=64)] = None,
    role: Annotated[str | None, Query(max_length=64)] = None,
    is_active: bool | None = None,
    sort: Annotated[str, Query(pattern="^(username|created_at|updated_at)$")] = "username",
    direction: Annotated[str, Query(pattern="^(asc|desc)$")] = "asc",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> UserPage:
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    if not platform and tenant_id is not None and tenant_id != caller.tenant_id:
        raise HTTPException(status_code=403, detail={"error_code": "TENANT_FORBIDDEN", "message": "Cannot list another tenant's users"})
    effective_tenant = tenant_id if platform else caller.tenant_id
    users, total = await _user_management_store(request).list_users(
        tenant_id=effective_tenant, query=q, role=role, is_active=is_active,
        sort=sort, direction=direction, limit=limit, offset=offset,
        exclude_roles=() if platform else settings.platform_admin_roles,
    )
    return UserPage(items=users, total=total, limit=limit, offset=offset)


@router.get("/users/tenants", response_model=TenantListResponse)
async def list_user_tenants(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> TenantListResponse:
    settings: Settings = _require_service(request, "settings", "Settings")
    if not is_platform_admin(caller, settings):
        raise HTTPException(status_code=403, detail={"error_code": "PLATFORM_ADMIN_REQUIRED", "message": "Platform admin required"})
    return TenantListResponse(items=await _user_management_store(request).list_tenants())


@router.post("/users", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
async def create_local_user(
    payload: UserCreateRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> UserPublic:
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    if platform and payload.tenant_id is None:
        raise HTTPException(status_code=422, detail={"error_code": "TENANT_REQUIRED", "message": "Platform admin must select a tenant"})
    if not platform and payload.tenant_id is not None and payload.tenant_id.strip().lower() != caller.tenant_id:
        raise HTTPException(status_code=403, detail={"error_code": "TENANT_FORBIDDEN", "message": "Cannot create a user for another tenant"})
    roles = tuple(payload.roles)
    store = _user_management_store(request)
    if platform and payload.tenant_id.strip().lower() not in await store.list_tenants() and not payload.confirm_new_tenant:
        raise HTTPException(
            status_code=409,
            detail={"error_code": "NEW_TENANT_CONFIRMATION_REQUIRED", "message": "Confirm creation of this new tenant"},
        )
    protected_roles = await _published_protected_roles(store)
    _validate_role_grants(list(roles), (), caller, settings, protected_roles)
    privileged = protected_roles | set(settings.protected_user_roles) | set(settings.platform_admin_roles) | set(settings.unbounded_scan_roles) | set(settings.admin_roles)
    if set(roles) & privileged and (payload.reason is None or not 10 <= len(payload.reason.strip()) <= 500):
        raise HTTPException(status_code=422, detail={"error_code": "REASON_REQUIRED", "message": "A reason is required when creating an account with protected roles"})
    try:
        created = await store.create_user(
            username=payload.username, password=payload.password,
            tenant_id=payload.tenant_id or caller.tenant_id, roles=roles,
            org_scopes=payload.org_scopes, actor=caller, reason=payload.reason,
        )
    except (UserNotFoundError, UserVersionConflictError, LastAdminError, ValueError) as exc:
        _raise_user_store_error(exc)
    return created.to_public()


@router.get("/users/audit/export", response_model=None)
async def export_user_admin_audit(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    tenant_id: Annotated[str | None, Query(max_length=64)] = None,
    output_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
    limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
) -> Response:
    """Export administrative events; available only to platform administrators."""
    settings: Settings = _require_service(request, "settings", "Settings")
    if not is_platform_admin(caller, settings):
        raise HTTPException(
            status_code=403,
            detail={"error_code": "PLATFORM_ADMIN_REQUIRED", "message": "Platform admin required"},
        )
    page = await _admin_audit_store(request).query(
        caller_tenant_id=caller.tenant_id, platform_admin=True,
        tenant_id=tenant_id, limit=limit, offset=0,
    )
    if not isinstance(page, AdminAuditPage):
        page = AdminAuditPage.model_validate(page)
    if output_format == "json":
        return JSONResponse(page.model_dump(mode="json"))
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow((
        "event_id", "tenant_id", "actor_tenant_id", "actor_user_id", "target_user_id",
        "target_username", "action", "before_state", "after_state", "reason",
        "trace_id", "outcome", "created_at",
    ))
    for event in page.items:
        writer.writerow(tuple(_csv_safe_cell(value) for value in (
            event.event_id, event.tenant_id, event.actor_tenant_id, event.actor_user_id,
            event.target_user_id or "", event.target_username, event.action,
            json.dumps(event.before_state, separators=(",", ":")) if event.before_state else "",
            json.dumps(event.after_state, separators=(",", ":")) if event.after_state else "",
            event.reason or "", event.trace_id, event.outcome, event.created_at.isoformat(),
        )))
    return Response(
        output.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=admin-audit.csv"},
    )


@router.get("/users/{user_id}", response_model=UserPublic)
async def get_local_user(
    user_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> UserPublic:
    settings: Settings = _require_service(request, "settings", "Settings")
    tenant = None if is_platform_admin(caller, settings) else caller.tenant_id
    user = await _user_management_store(request).get_user(user_id, tenant_id=tenant)
    if user is None:
        raise HTTPException(status_code=404, detail={"error_code": "USER_NOT_FOUND", "message": "User not found"})
    if not is_platform_admin(caller, settings) and set(user.roles) & set(settings.platform_admin_roles):
        raise HTTPException(status_code=404, detail={"error_code": "USER_NOT_FOUND", "message": "User not found"})
    return user.to_public()


@router.patch("/users/{user_id}", response_model=UserPublic)
async def update_local_user(
    user_id: UUID,
    payload: UserUpdateRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> UserPublic:
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    tenant = None if platform else caller.tenant_id
    store = _user_management_store(request)
    existing = await store.get_user(user_id, tenant_id=tenant)
    if existing is None or (not platform and set(existing.roles) & set(settings.platform_admin_roles)):
        raise HTTPException(status_code=404, detail={"error_code": "USER_NOT_FOUND", "message": "User not found"})
    if existing.username == caller.user_id:
        raise HTTPException(status_code=403, detail={"error_code": "SELF_ADMIN_CHANGE_FORBIDDEN", "message": "Use self-service password change"})
    changes = {
        key: getattr(payload, key)
        for key in ("roles", "org_scopes", "tenant_id", "is_active")
        if key in payload.model_fields_set and getattr(payload, key) is not None
    }
    if "tenant_id" in changes and not platform:
        raise HTTPException(status_code=403, detail={"error_code": "TENANT_FORBIDDEN", "message": "Only platform admins may move users"})
    if "tenant_id" in changes and changes["tenant_id"].strip().lower() == existing.tenant_id.lower():
        changes.pop("tenant_id")
    tenant_change = "tenant_id" in changes and changes["tenant_id"].strip().lower() != existing.tenant_id.lower()
    if tenant_change and existing.last_login_at is not None:
        raise HTTPException(status_code=409, detail={"error_code": "USER_TENANT_MOVE_NOT_ALLOWED", "message": "A user who has signed in cannot be moved to another tenant"})
    if tenant_change and changes["tenant_id"].strip().lower() not in await store.list_tenants() and not payload.confirm_new_tenant:
        raise HTTPException(status_code=409, detail={"error_code": "NEW_TENANT_CONFIRMATION_REQUIRED", "message": "Confirm creation of this new tenant"})
    protected_roles = await _published_protected_roles(store)
    privileged = protected_roles | set(settings.protected_user_roles) | set(settings.platform_admin_roles) | set(settings.unbounded_scan_roles) | set(settings.admin_roles)
    protected_role_change = "roles" in changes and bool((set(changes["roles"]) ^ set(existing.roles)) & privileged)
    disabling = existing.is_active and changes.get("is_active") is False
    if (tenant_change or protected_role_change or disabling) and (
        payload.reason is None or not 10 <= len(payload.reason.strip()) <= 500
    ):
        raise HTTPException(status_code=422, detail={"error_code": "REASON_REQUIRED", "message": "A reason is required for this account change"})
    if "roles" in changes:
        _validate_role_grants(changes["roles"], existing.roles, caller, settings, protected_roles)
    try:
        updated = await store.update_user(
            user_id, expected_version=payload.version, actor=caller,
            admin_roles=settings.admin_roles, platform_roles=settings.platform_admin_roles,
            changes=changes, reason=payload.reason,
        )
    except (UserNotFoundError, UserVersionConflictError, LastAdminError, ValueError) as exc:
        _raise_user_store_error(exc)
    return updated.to_public()


@router.post("/users/{user_id}/reset-password", response_model=UserPublic)
async def reset_local_user_password(
    user_id: UUID,
    payload: UserPasswordResetRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> UserPublic:
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    user = await _user_management_store(request).get_user(
        user_id, tenant_id=None if platform else caller.tenant_id
    )
    if user is None or user.username == caller.user_id or (
        not platform and set(user.roles) & set(settings.platform_admin_roles)
    ):
        raise HTTPException(status_code=404 if user is None else 403, detail={"error_code": "USER_NOT_FOUND", "message": "User not found or cannot be managed"})
    try:
        updated = await _user_management_store(request).reset_password(
            user_id, password=payload.password, expected_version=payload.version,
            actor=caller, reason=payload.reason,
        )
    except (UserNotFoundError, UserVersionConflictError, LastAdminError, ValueError) as exc:
        _raise_user_store_error(exc)
    return updated.to_public()


@router.post("/users/{user_id}/revoke-sessions", response_model=UserPublic)
async def revoke_local_user_sessions(
    user_id: UUID,
    payload: UserRevokeSessionsRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> UserPublic:
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    user = await _user_management_store(request).get_user(
        user_id, tenant_id=None if platform else caller.tenant_id
    )
    if user is None or user.username == caller.user_id or (
        not platform and set(user.roles) & set(settings.platform_admin_roles)
    ):
        raise HTTPException(status_code=404 if user is None else 403, detail={"error_code": "USER_NOT_FOUND", "message": "User not found or cannot be managed"})
    try:
        updated = await _user_management_store(request).revoke_sessions(
            user_id, expected_version=payload.version, actor=caller, reason=payload.reason
        )
    except (UserNotFoundError, UserVersionConflictError, LastAdminError, ValueError) as exc:
        _raise_user_store_error(exc)
    return updated.to_public()


@router.get("/users/{user_id}/audit-events", response_model=AdminAuditPage)
async def list_user_admin_audit(
    user_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminAuditPage:
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    target = await _user_management_store(request).get_user(
        user_id, tenant_id=None if platform else caller.tenant_id
    )
    if target is None or (not platform and set(target.roles) & set(settings.platform_admin_roles)):
        raise HTTPException(status_code=404, detail={"error_code": "USER_NOT_FOUND", "message": "User not found"})
    page = await _admin_audit_store(request).query(
        caller_tenant_id=caller.tenant_id, platform_admin=platform,
        target_user_id=user_id, limit=limit, offset=offset,
    )
    return page if isinstance(page, AdminAuditPage) else AdminAuditPage.model_validate(page)


class SystemSettingsUpdateRequest(BaseModel):
    """Payload for updating global system settings overrides."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    updates: dict[str, Any] = Field(default_factory=dict)
    reset_keys: list[str] = Field(default_factory=list)
    secret_updates: dict[str, str | None] = Field(default_factory=dict)
    reason: str = Field(min_length=10, max_length=500)


class EmbeddingTestRequest(BaseModel):
    """Optional overrides to test live embedding connectivity before saving."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    embed_base_url: str | None = None
    embed_model: str | None = None
    embed_dim: int | None = Field(default=None, ge=64, le=4096)
    embed_timeout_ms: int | None = Field(default=None, ge=50)
    embed_api_key: str | None = None
    clear_api_key: bool = False


class EmbeddingTestResponse(BaseModel):
    """Connectivity probe result for the configured OpenAI-compatible embedding API."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    latency_ms: float
    dimension: int | None = None
    error: str | None = None
    error_reason: str | None = None


def _system_settings_store(request: Request) -> SystemSettingsStore:
    store = getattr(request.app.state, "system_settings_store", None)
    if store is not None:
        return store
    cipher = getattr(request.app.state, "cipher", None)
    meta_db = getattr(request.app.state, "meta_db", None)
    if cipher is not None and meta_db is not None:
        return SystemSettingsStore(meta_db, cipher)
    return _require_service(request, "system_settings_store", "System settings store")


def _env_and_boot_settings(request: Request) -> tuple[Settings, Settings]:
    active_settings: Settings = _require_service(request, "settings", "Settings")
    env_settings = getattr(request.app.state, "env_settings", None)
    boot_settings = getattr(request.app.state, "boot_settings", None)
    return (
        env_settings if isinstance(env_settings, Settings) else active_settings,
        boot_settings if isinstance(boot_settings, Settings) else active_settings,
    )


@router.get("/system-settings", response_model=SystemSettingsSnapshot)
async def get_system_settings(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_platform_admin_caller)],
) -> SystemSettingsSnapshot:
    """Inspect all platform configuration settings, env defaults, and pending restarts."""
    env_settings, boot_settings = _env_and_boot_settings(request)
    store = _system_settings_store(request)
    return await store.get_snapshot(
        env_settings=env_settings,
        boot_settings=boot_settings,
    )


@router.put("/system-settings", response_model=SystemSettingsSnapshot)
async def update_system_settings(
    payload: SystemSettingsUpdateRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_platform_admin_caller)],
) -> SystemSettingsSnapshot:
    """Update platform configuration overrides, audit diff, and hot-apply runtime settings."""
    env_settings, boot_settings = _env_and_boot_settings(request)
    store = _system_settings_store(request)
    try:
        snapshot, effective_settings = await store.update(
            expected_version=payload.version,
            updates=payload.updates,
            reset_keys=payload.reset_keys,
            secret_updates=payload.secret_updates,
            reason=payload.reason,
            caller=caller,
            env_settings=env_settings,
            boot_settings=boot_settings,
        )
    except SystemSettingsError as exc:
        raise HTTPException(
            status_code=exc.http_status,
            detail={
                "error_code": exc.error_code,
                "message": str(exc),
                "details": exc.details,
            },
        ) from exc

    apply_runtime_settings(request.app.state, effective_settings)
    return snapshot


@router.post("/system-settings/test-embedding", response_model=EmbeddingTestResponse)
async def test_embedding_connection(
    payload: EmbeddingTestRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_platform_admin_caller)],
) -> EmbeddingTestResponse:
    """Probe the OpenAI-compatible /embeddings endpoint with active or candidate settings."""
    active_settings: Settings = _require_service(request, "settings", "Settings")
    base_url = (payload.embed_base_url or active_settings.embed_base_url).strip()
    model = (payload.embed_model or active_settings.embed_model).strip()
    expected_dim = payload.embed_dim or active_settings.embed_dim
    timeout_ms = payload.embed_timeout_ms or active_settings.embed_timeout_ms
    if payload.clear_api_key:
        api_key: str | None = None
    elif payload.embed_api_key is not None and payload.embed_api_key.strip():
        api_key = payload.embed_api_key.strip()
    elif active_settings.embed_api_key is not None:
        api_key = active_settings.embed_api_key.get_secret_value()
    else:
        api_key = None

    if not base_url.lower().startswith(("http://", "https://")):
        return EmbeddingTestResponse(
            ok=False,
            latency_ms=0.0,
            error="embed_base_url must start with http:// or https://",
            error_reason="invalid_url",
        )

    start = time.perf_counter()
    try:
        client = EmbeddingClient(
            base_url=base_url,
            model=model,
            api_key=api_key,
            expected_dim=expected_dim,
            timeout_ms=timeout_ms,
        )
        vectors = await client.embed_documents(["semantic-layer connectivity probe"])
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return EmbeddingTestResponse(
            ok=True,
            latency_ms=latency_ms,
            dimension=len(vectors[0]) if vectors else expected_dim,
        )
    except (EmbeddingError, ValueError) as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return EmbeddingTestResponse(
            ok=False,
            latency_ms=latency_ms,
            error=str(exc),
            error_reason=getattr(exc, "reason", "invalid_configuration"),
        )


@router.get("/system-settings/audit-events", response_model=AdminAuditPage)
async def list_system_settings_audit_events(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_platform_admin_caller)],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminAuditPage:
    """List immutable system settings change history."""
    page = await _admin_audit_store(request).query(
        caller_tenant_id=caller.tenant_id,
        platform_admin=True,
        target_username=SYSTEM_SETTINGS_TARGET,
        action=SYSTEM_SETTINGS_AUDIT_ACTION,
        limit=limit,
        offset=offset,
    )
    return page if isinstance(page, AdminAuditPage) else AdminAuditPage.model_validate(page)


# ---------------------------------------------------------------------------
# Revocable, agent-scoped MCP JWT tokens
# ---------------------------------------------------------------------------


class McpTokenCreateRequest(BaseModel):
    """Request payload for minting a revocable, agent-scoped MCP JWT token."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    subject: str = Field(min_length=1, max_length=128)
    tenant_id: str | None = None
    roles: list[str] = Field(default_factory=list, max_length=32)
    org_scopes: list[str] = Field(default_factory=list, max_length=100)
    expires_in: McpTokenExpiryPreset = "30d"


class McpTokenCreateResponse(BaseModel):
    """One-time response containing the newly minted raw JWT and its stored metadata."""

    model_config = ConfigDict(frozen=True)

    token: str
    record: McpTokenPublic


class McpTokenOptionsResponse(BaseModel):
    """Role/tenant constraints and signing readiness for the MCP token creation form."""

    model_config = ConfigDict(frozen=True)

    allowed_roles: list[str]
    default_tenant_id: str
    can_select_tenant: bool
    hs256_enabled: bool


def _mcp_token_store(request: Request) -> McpTokenStore:
    return _require_service(request, "mcp_token_store", "MCP token store")


def _allowed_mcp_token_roles(settings: Settings, *, platform: bool) -> list[str]:
    if platform:
        roles = [
            *settings.tenant_delegable_roles,
            *settings.admin_roles,
            *settings.platform_admin_roles,
        ]
    else:
        protected = set(settings.protected_user_roles)
        roles = [role for role in settings.tenant_delegable_roles if role not in protected]
    seen: list[str] = []
    for role in roles:
        cleaned = role.strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    return seen


@router.get("/mcp-tokens/options", response_model=McpTokenOptionsResponse)
async def get_mcp_token_options(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> McpTokenOptionsResponse:
    """Return allowed roles, tenant selection rights, and HS256 signing readiness."""
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    hs256_enabled = bool(
        settings.jwt_secret is not None
        and settings.jwt_secret.get_secret_value().strip()
        and "HS256" in settings.jwt_algorithms
    )
    return McpTokenOptionsResponse(
        allowed_roles=_allowed_mcp_token_roles(settings, platform=platform),
        default_tenant_id=caller.tenant_id,
        can_select_tenant=platform,
        hs256_enabled=hs256_enabled,
    )


@router.get("/mcp-tokens", response_model=McpTokenPage)
async def list_mcp_tokens(
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
    tenant_id: str | None = None,
    token_status: Annotated[
        Literal["all", "active", "revoked", "expired"],
        Query(alias="status"),
    ] = "all",
    search: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> McpTokenPage:
    """List revocable MCP token metadata with tenant isolation."""
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    try:
        return await _mcp_token_store(request).list_tokens(
            caller_tenant_id=caller.tenant_id,
            platform_admin=platform,
            tenant_id=tenant_id,
            status=token_status,
            search=search,
            limit=limit,
            offset=offset,
        )
    except McpTokenForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "INVALID_REQUEST", "message": str(exc)},
        ) from exc


@router.post(
    "/mcp-tokens",
    response_model=McpTokenCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_mcp_token(
    payload: McpTokenCreateRequest,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> McpTokenCreateResponse:
    """Mint a revocable, agent-scoped MCP JWT token and return it once."""
    from uuid import uuid4

    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)

    try:
        clean_name = normalize_token_name(payload.name)
        clean_subject = normalize_subject(payload.subject)
        clean_roles = normalize_roles(payload.roles)
        clean_scopes = normalize_org_scopes(payload.org_scopes)
        requested_tenant = (
            normalize_tenant_id(payload.tenant_id)
            if payload.tenant_id and payload.tenant_id.strip()
            else caller.tenant_id
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "INVALID_REQUEST", "message": str(exc)},
        ) from exc

    if not platform and requested_tenant != caller.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "TENANT_FORBIDDEN",
                "message": "Tenant administrators may only issue tokens for their own tenant",
            },
        )

    if not platform:
        delegable = set(settings.tenant_delegable_roles) - set(settings.protected_user_roles)
        forbidden_roles = [role for role in clean_roles if role not in delegable]
        if forbidden_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "ROLE_FORBIDDEN",
                    "message": f"Role(s) not allowed for tenant administrators: {', '.join(forbidden_roles)}",
                },
            )

    token_id = uuid4()
    now_ts = int(time.time())
    ttl_sec = MCP_TOKEN_EXPIRY_TTL_SEC[payload.expires_in]
    expires_at = (
        None
        if payload.expires_in == "never"
        else datetime.fromtimestamp(now_ts + ttl_sec, tz=UTC)
    )

    try:
        raw_token, _issued_ttl = issue_access_token(
            tenant_id=requested_tenant,
            user_id=clean_subject,
            roles=clean_roles,
            org_scopes=clean_scopes,
            settings=settings,
            ttl_sec=ttl_sec,
            now=now_ts,
            auth_type="mcp_token",
            token_id=token_id,
        )
    except AuthError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error_code": "JWT_SIGNING_UNAVAILABLE", "message": exc.detail},
        ) from exc

    record = await _mcp_token_store(request).create(
        token_id=token_id,
        name=clean_name,
        tenant_id=requested_tenant,
        subject=clean_subject,
        roles=clean_roles,
        org_scopes=clean_scopes,
        token_prefix=build_token_hint(raw_token),
        expires_at=expires_at,
        actor_tenant_id=caller.tenant_id,
        actor_user_id=caller.user_id,
        trace_id=caller.trace_id,
    )
    return McpTokenCreateResponse(token=raw_token, record=record)


@router.post("/mcp-tokens/{token_id}/revoke", response_model=McpTokenPublic)
async def revoke_mcp_token(
    token_id: UUID,
    request: Request,
    caller: Annotated[CallerContext, Depends(require_admin_caller)],
) -> McpTokenPublic:
    """Soft-revoke an MCP token so subsequent requests fail immediately."""
    settings: Settings = _require_service(request, "settings", "Settings")
    platform = is_platform_admin(caller, settings)
    try:
        return await _mcp_token_store(request).revoke(
            token_id=token_id,
            actor_tenant_id=caller.tenant_id,
            actor_user_id=caller.user_id,
            platform_admin=platform,
            trace_id=caller.trace_id,
        )
    except McpTokenNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "MCP_TOKEN_NOT_FOUND", "message": str(exc)},
        ) from exc
    except McpTokenForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "TENANT_FORBIDDEN", "message": str(exc)},
        ) from exc
    except McpTokenAlreadyRevokedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "MCP_TOKEN_ALREADY_REVOKED", "message": str(exc)},
        ) from exc
