from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from semantic_layer.auth.admin import (
    assert_tenant_access,
    is_platform_admin,
    require_admin_caller,
)
from semantic_layer.auth.context import CallerContext, require_caller_context
from semantic_layer.config import Settings
from semantic_layer.execution.drivers._common import maybe_await
from semantic_layer.execution.executor import ReadOnlyViolation
from semantic_layer.execution.pool_manager import (
    ConnectionTestResult,
    DatasourceNotFoundError,
    test_datasource_connection,
)
from semantic_layer.service.agent_service import AuditStatus
from semantic_layer.storage.audit import AuditQueryFilter, AuditQueryPage
from semantic_layer.storage.crawler import StoredTableSnapshot
from semantic_layer.storage.datasources import (
    DatasourceCreateInput,
    DatasourcePublic,
    DatasourceRecord,
    DatasourceUpdateInput,
)
from semantic_layer.storage.publisher import (
    DomainNotFoundError,
    DomainSummary,
    ModelVersionSummary,
    PublishDatasourceNotFoundError,
    PublishResult,
    PublishValidationError,
)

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
        if matched.tenant_id is not None or matched.allowed_tenants:
            assert_tenant_access(
                caller,
                matched.tenant_id,
                settings=settings,
                allowed_tenants=matched.allowed_tenants,
            )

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
    settings: Settings = _require_service(request, "settings", "Settings")
    model_publisher = _require_service(request, "model_publisher", "Model publisher")

    if is_platform_admin(caller, settings):
        effective_tenant_id = payload.tenant_id
    else:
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
