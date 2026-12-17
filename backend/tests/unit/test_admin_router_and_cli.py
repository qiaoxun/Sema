from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from semantic_layer.api.admin_router import router as admin_router
from semantic_layer.auth.context import CallerContext
from semantic_layer.auth.crypto import CredentialCipher
from semantic_layer.cli import semanticctl
from semantic_layer.config import Settings
from semantic_layer.domain.validator import ValidationIssue, ValidationResult
from semantic_layer.execution.executor import ReadOnlyViolation
from semantic_layer.execution.pool_manager import ConnectionTestResult
from semantic_layer.storage.audit import (
    AuditLogEntry,
    AuditQueryFilter,
    AuditQueryPage,
)
from semantic_layer.storage.datasources import (
    DatasourceCreateInput,
    DatasourceRecord,
    DatasourceUpdateInput,
    compute_config_hash,
)
from semantic_layer.storage.publisher import (
    DomainNotFoundError,
    PublishDatasourceNotFoundError,
    PublishResult,
    PublishValidationError,
)

_JWT_SECRET = "admin-router-test-secret-at-least-32-bytes"
_MASTER_KEY_B64 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _settings(**overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "meta_db_dsn": "postgresql://user:pass@localhost:5432/meta",
        "master_key": _MASTER_KEY_B64,
        "jwt_secret": _JWT_SECRET,
        "admin_roles": ("admin", "semantic_admin"),
        "platform_admin_roles": ("platform_admin",),
        "hide_sql_roles": ("masked_admin",),
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _make_token(
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "user-1",
    roles: list[str] | tuple[str, ...] = ("admin",),
) -> str:
    return jwt.encode(
        {
            "tenant_id": tenant_id,
            "sub": user_id,
            "roles": list(roles),
            "exp": datetime.now(UTC) + timedelta(minutes=10),
        },
        _JWT_SECRET,
        algorithm="HS256",
    )


def _auth_headers(**kwargs: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_token(**kwargs)}"}


def _valid_domain_yaml(domain: str = "sales", datasource: str = "prod_pg") -> str:
    return (
        'version: "1.0"\n'
        f"domain: {domain}\n"
        f"datasource: {datasource}\n"
        "entities:\n"
        "  - name: orders\n"
        "    primary_key: order_id\n"
        "    measures:\n"
        "      - name: amt\n"
        "        column: amt\n"
        "        type: decimal\n"
        "    dimensions:\n"
        "      - name: order_id\n"
        "        column: order_id\n"
        "        type: string\n"
        "metrics:\n"
        "  - name: gmv\n"
        "    type: atomic\n"
        "    entity: orders\n"
        '    expression: "SUM(amt)"\n'
    )


# ---------------------------------------------------------------------------
# In-memory fakes for Admin Control-Plane router tests
# ---------------------------------------------------------------------------


class _FakeDatasourceStore:
    def __init__(self, settings: Settings) -> None:
        self._cipher = CredentialCipher.from_settings(settings)
        self._records: dict[UUID, DatasourceRecord] = {}

    async def create(
        self,
        data: DatasourceCreateInput,
        *,
        tenant_id: str | None = None,
    ) -> DatasourceRecord:
        ds_id = uuid.uuid4()
        effective_tenant_id = tenant_id if tenant_id is not None else data.tenant_id
        encrypted_secret, secret_kid = self._cipher.encrypt(
            data.password.get_secret_value(),
            str(ds_id),
        )
        now = datetime.now(UTC)
        config_hash = compute_config_hash(
            dialect=data.dialect,
            host=data.host,
            port=data.port,
            database_name=data.database_name,
            username=data.username,
            encrypted_secret=encrypted_secret,
            secret_kid=secret_kid,
            ssl_mode=data.ssl_mode,
            pool_config=dict(data.pool_config),
            query_timeout_sec=data.query_timeout_sec,
        )
        record = DatasourceRecord(
            id=ds_id,
            name=data.name,
            tenant_id=effective_tenant_id,
            dialect=data.dialect,
            host=data.host,
            port=data.port,
            database_name=data.database_name,
            username=data.username,
            encrypted_secret=encrypted_secret,
            secret_kid=secret_kid,
            ssl_mode=data.ssl_mode,
            pool_config=dict(data.pool_config),
            max_limit_rows=data.max_limit_rows,
            query_timeout_sec=data.query_timeout_sec,
            config_hash=config_hash,
            created_at=now,
            updated_at=now,
        )
        self._records[ds_id] = record
        return record

    async def get_by_id(self, datasource_id: UUID | str) -> DatasourceRecord | None:
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        return self._records.get(ds_id)

    async def get_by_name(self, name: str) -> DatasourceRecord | None:
        for rec in self._records.values():
            if rec.name == name:
                return rec
        return None

    async def list(
        self,
        tenant_id: str | None = None,
        *,
        include_global: bool = False,
    ) -> list[DatasourceRecord]:
        items = list(self._records.values())
        if tenant_id is not None:
            if include_global:
                items = [r for r in items if r.tenant_id in (tenant_id, None)]
            else:
                items = [r for r in items if r.tenant_id == tenant_id]
        return sorted(items, key=lambda r: r.name)

    async def update(
        self,
        datasource_id: UUID | str,
        patch: DatasourceUpdateInput,
    ) -> DatasourceRecord | None:
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        existing = self._records.get(ds_id)
        if existing is None:
            return None
        updates: dict[str, Any] = {}
        for field_name in (
            "name",
            "dialect",
            "host",
            "port",
            "database_name",
            "username",
            "tenant_id",
            "ssl_mode",
            "pool_config",
            "max_limit_rows",
            "query_timeout_sec",
        ):
            if field_name in patch.model_fields_set:
                val = getattr(patch, field_name)
                if val is not None or field_name == "tenant_id":
                    updates[field_name] = val

        encrypted_secret = existing.encrypted_secret
        secret_kid = existing.secret_kid
        if "password" in patch.model_fields_set and patch.password is not None:
            encrypted_secret, secret_kid = self._cipher.encrypt(
                patch.password.get_secret_value(),
                str(ds_id),
            )
            updates["encrypted_secret"] = encrypted_secret
            updates["secret_kid"] = secret_kid

        merged = existing.model_copy(update={**updates, "updated_at": datetime.now(UTC)})
        config_hash = compute_config_hash(
            dialect=merged.dialect,
            host=merged.host,
            port=merged.port,
            database_name=merged.database_name,
            username=merged.username,
            encrypted_secret=merged.encrypted_secret,
            secret_kid=merged.secret_kid,
            ssl_mode=merged.ssl_mode,
            pool_config=merged.pool_config,
            query_timeout_sec=merged.query_timeout_sec,
        )
        updated = merged.model_copy(update={"config_hash": config_hash})
        self._records[ds_id] = updated
        return updated

    async def delete(self, datasource_id: UUID | str) -> bool:
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        return self._records.pop(ds_id, None) is not None

    def decrypt_password(self, record: DatasourceRecord) -> str:
        return self._cipher.decrypt(
            record.encrypted_secret,
            record.secret_kid,
            str(record.id),
        ).decode("utf-8")


@dataclass
class _FakePoolManager:
    invalidated: list[str] = field(default_factory=list)
    strict_readonly: bool = True

    async def invalidate(self, datasource_name: str) -> None:
        self.invalidated.append(datasource_name)


@dataclass
class _FakeSchemaCrawler:
    calls: list[tuple[str, list[str]]] = field(default_factory=list)

    async def crawl(self, datasource_name: str, schemas: list[str]) -> dict[str, Any]:
        self.calls.append((datasource_name, list(schemas)))
        return {
            "datasource_id": "ds-123",
            "tables_crawled": 2,
            "snapshots": [
                {
                    "schema_name": schemas[0],
                    "table_name": "orders",
                    "table_comment": "Orders table",
                    "columns_json": [],
                    "partition_info": None,
                },
                {
                    "schema_name": schemas[0],
                    "table_name": "customers",
                    "table_comment": None,
                    "columns_json": [],
                    "partition_info": None,
                },
            ],
        }


class _FakeModelPublisher:
    def __init__(self) -> None:
        self.published: dict[str, dict[str, Any]] = {}
        self.missing_datasource_domains: set[str] = set()

    def validate_bundle(self, files: dict[str, str]) -> ValidationResult:
        if "broken" in files.get("domain.yaml", ""):
            return ValidationResult(
                valid=False,
                issues=[
                    ValidationIssue(
                        rule_id="VAL-007",
                        severity="ERROR",
                        message="Atomic metric must contain an aggregate function",
                        file_path="domain.yaml",
                        line=19,
                        asset_id="bad_atomic",
                    )
                ],
            )
        return ValidationResult(valid=True, issues=[])

    async def publish(
        self,
        domain: str,
        files: dict[str, str],
        *,
        created_by: str,
        tenant_id: str | None = None,
        datasource_id: str | UUID | None = None,
    ) -> PublishResult:
        validation = self.validate_bundle(files)
        if not validation.valid:
            raise PublishValidationError(validation)
        if domain in self.missing_datasource_domains:
            raise PublishDatasourceNotFoundError(f"Datasource for '{domain}' not found")
        prev = self.published.get(domain)
        version_num = int(prev["version_num"]) + 1 if prev else 1
        checksum = f"sha256-{domain}-v{version_num}"
        self.published[domain] = {
            "domain": domain,
            "version_num": version_num,
            "checksum_sha256": checksum,
            "tenant_id": tenant_id,
            "files": dict(files),
            "created_by": created_by,
        }
        return PublishResult(
            domain=domain,
            version_id=str(uuid.uuid4()),
            version_num=version_num,
            checksum_sha256=checksum,
            assets_indexed=3,
            warnings=["EmbeddingClient is not configured; lexical fallback active."],
        )

    async def export_domain(self, domain: str) -> dict[str, Any]:
        entry = self.published.get(domain)
        if entry is None:
            raise DomainNotFoundError(f"Published domain '{domain}' was not found.")
        return {
            "domain": entry["domain"],
            "version_num": entry["version_num"],
            "checksum_sha256": entry["checksum_sha256"],
            "tenant_id": entry["tenant_id"],
            "files": dict(entry["files"]),
        }


@dataclass
class _FakeIRCache:
    refresh_calls: int = 0
    fail_refresh: bool = False

    async def refresh(self) -> None:
        self.refresh_calls += 1
        if self.fail_refresh:
            raise RuntimeError("transient cache sync failure")


class _FakeAuditQueryStore:
    def __init__(self, entries: list[AuditLogEntry]) -> None:
        self._entries = entries
        self.seen_calls: list[tuple[AuditQueryFilter, CallerContext, bool]] = []

    async def query_logs(
        self,
        flt: AuditQueryFilter,
        *,
        caller: CallerContext,
        is_platform_admin: bool,
    ) -> AuditQueryPage:
        self.seen_calls.append((flt, caller, is_platform_admin))
        filtered = list(self._entries)
        if not is_platform_admin:
            filtered = [e for e in filtered if e.tenant_id == caller.tenant_id]
        elif flt.tenant_id is not None:
            filtered = [e for e in filtered if e.tenant_id == flt.tenant_id]

        if flt.user_id is not None:
            filtered = [e for e in filtered if e.user_id == flt.user_id]
        if flt.status is not None:
            filtered = [e for e in filtered if e.status == flt.status]
        if flt.query_id is not None:
            filtered = [e for e in filtered if e.query_id == flt.query_id]
        if flt.domain_name is not None:
            filtered = [e for e in filtered if e.domain_name == flt.domain_name]
        if flt.start_time is not None:
            filtered = [e for e in filtered if e.created_at >= flt.start_time]
        if flt.end_time is not None:
            filtered = [e for e in filtered if e.created_at <= flt.end_time]

        total = len(filtered)
        page_items = filtered[flt.offset : flt.offset + flt.limit]
        masked_items = [
            item.model_copy(
                update={
                    "compiled_sql": item.compiled_sql if caller.can_view_compiled_sql else None
                }
            )
            for item in page_items
        ]
        return AuditQueryPage(
            items=masked_items,
            total=total,
            limit=flt.limit,
            offset=flt.offset,
        )


def _build_admin_test_app(
    *,
    settings: Settings | None = None,
    datasource_store: _FakeDatasourceStore | None = None,
    pool_manager: _FakePoolManager | None = None,
    schema_crawler: _FakeSchemaCrawler | None = None,
    model_publisher: _FakeModelPublisher | None = None,
    audit_query_store: _FakeAuditQueryStore | None = None,
    ir_cache: _FakeIRCache | None = None,
) -> tuple[FastAPI, TestClient]:
    cfg = settings or _settings()
    app = FastAPI()
    app.state.settings = cfg
    if datasource_store is not None:
        app.state.datasource_store = datasource_store
    if pool_manager is not None:
        app.state.pool_manager = pool_manager
    if schema_crawler is not None:
        app.state.schema_crawler = schema_crawler
    if model_publisher is not None:
        app.state.model_publisher = model_publisher
    if audit_query_store is not None:
        app.state.audit_query_store = audit_query_store
    if ir_cache is not None:
        app.state.ir_cache = ir_cache
    app.include_router(admin_router)
    return app, TestClient(app)


# ---------------------------------------------------------------------------
# Admin REST Endpoint Tests
# ---------------------------------------------------------------------------


def test_admin_endpoints_enforce_auth_and_admin_rbac_while_preserving_ping() -> None:
    cfg = _settings()
    ds_store = _FakeDatasourceStore(cfg)
    audit_store = _FakeAuditQueryStore([])
    _, client = _build_admin_test_app(
        settings=cfg,
        datasource_store=ds_store,
        pool_manager=_FakePoolManager(),
        schema_crawler=_FakeSchemaCrawler(),
        model_publisher=_FakeModelPublisher(),
        audit_query_store=audit_store,
    )

    # Unauthenticated -> 401
    assert client.get("/api/v1/admin/datasources").status_code == 401
    assert client.get("/api/v1/admin/audit/queries").status_code == 401

    # Non-admin analyst -> /ping allowed, control-plane endpoints 403
    analyst_headers = _auth_headers(roles=["analyst"])
    ping_resp = client.get("/api/v1/admin/ping", headers=analyst_headers)
    assert ping_resp.status_code == 200
    assert ping_resp.json() == {"status": "ok", "scope": "admin"}

    for method, path, body in (
        ("GET", "/api/v1/admin/datasources", None),
        ("POST", "/api/v1/admin/models/sales/validate", {"files": {"domain.yaml": "x: 1"}}),
        ("GET", "/api/v1/admin/audit/queries", None),
    ):
        resp = client.request(method, path, headers=analyst_headers, json=body)
        assert resp.status_code == 403
        assert resp.json()["detail"]["error_code"] == "ADMIN_FORBIDDEN"


def test_admin_endpoints_return_503_when_required_service_missing() -> None:
    _, client = _build_admin_test_app(settings=_settings())
    headers = _auth_headers(roles=["admin"])

    assert client.get("/api/v1/admin/datasources", headers=headers).status_code == 503
    assert (
        client.post(
            "/api/v1/admin/models/sales/validate",
            headers=headers,
            json={"files": {"domain.yaml": "a: 1"}},
        ).status_code
        == 503
    )
    assert client.get("/api/v1/admin/audit/queries", headers=headers).status_code == 503


def test_datasource_crud_tenant_isolation_and_secret_redaction() -> None:
    cfg = _settings()
    ds_store = _FakeDatasourceStore(cfg)
    pool_mgr = _FakePoolManager()
    _, client = _build_admin_test_app(
        settings=cfg,
        datasource_store=ds_store,
        pool_manager=pool_mgr,
    )

    headers_a = _auth_headers(tenant_id="tenant-a", roles=["admin"])
    headers_b = _auth_headers(tenant_id="tenant-b", roles=["admin"])
    headers_plat = _auth_headers(tenant_id="ops", roles=["platform_admin"])

    # Tenant admin cannot create a datasource for another tenant
    bad_create = client.post(
        "/api/v1/admin/datasources",
        headers=headers_a,
        json={
            "name": "ds_foreign",
            "dialect": "postgresql",
            "host": "db.internal",
            "port": 5432,
            "database_name": "wh",
            "username": "ro_user",
            "password": "super-secret-password",
            "tenant_id": "tenant-b",
        },
    )
    assert bad_create.status_code == 403
    assert bad_create.json()["detail"]["error_code"] == "TENANT_FORBIDDEN"

    # Tenant admin creates datasource (defaults tenant_id to caller.tenant_id)
    create_a = client.post(
        "/api/v1/admin/datasources",
        headers=headers_a,
        json={
            "name": "ds_a",
            "dialect": "postgresql",
            "host": "db-a.internal",
            "port": 5432,
            "database_name": "wh_a",
            "username": "ro_a",
            "password": "secret-password-a",
        },
    )
    assert create_a.status_code == 201, create_a.text
    body_a = create_a.json()
    ds_a_id = body_a["id"]
    assert body_a["tenant_id"] == "tenant-a"
    assert "encrypted_secret" not in body_a
    assert "password" not in body_a
    assert "secret-password-a" not in create_a.text

    # Platform admin creates datasource for tenant-b
    create_b = client.post(
        "/api/v1/admin/datasources",
        headers=headers_plat,
        json={
            "name": "ds_b",
            "dialect": "mysql",
            "host": "db-b.internal",
            "port": 3306,
            "database_name": "wh_b",
            "username": "ro_b",
            "password": "secret-password-b",
            "tenant_id": "tenant-b",
        },
    )
    assert create_b.status_code == 201
    ds_b_id = create_b.json()["id"]

    # List isolation: tenant-a sees only ds_a, platform_admin sees both
    list_a = client.get("/api/v1/admin/datasources", headers=headers_a)
    assert list_a.status_code == 200
    assert [item["name"] for item in list_a.json()] == ["ds_a"]

    list_plat = client.get("/api/v1/admin/datasources", headers=headers_plat)
    assert list_plat.status_code == 200
    assert [item["name"] for item in list_plat.json()] == ["ds_a", "ds_b"]

    # Tenant-b cannot update or delete tenant-a's datasource
    assert (
        client.put(
            f"/api/v1/admin/datasources/{ds_a_id}",
            headers=headers_b,
            json={"host": "evil.internal"},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/admin/datasources/{ds_a_id}",
            headers=headers_b,
        ).status_code
        == 403
    )

    # Tenant-a updates own datasource -> invalidates pool_manager
    upd_a = client.put(
        f"/api/v1/admin/datasources/{ds_a_id}",
        headers=headers_a,
        json={"host": "db-a-new.internal"},
    )
    assert upd_a.status_code == 200
    assert upd_a.json()["host"] == "db-a-new.internal"
    assert "encrypted_secret" not in upd_a.json()
    assert pool_mgr.invalidated[-1] == "ds_a"

    # Platform admin deletes ds_b -> invalidates pool_manager, missing id returns 404
    del_b = client.delete(f"/api/v1/admin/datasources/{ds_b_id}", headers=headers_plat)
    assert del_b.status_code == 200
    assert pool_mgr.invalidated[-1] == "ds_b"
    assert (
        client.delete(f"/api/v1/admin/datasources/{ds_b_id}", headers=headers_plat).status_code
        == 404
    )
    assert (
        client.put(
            f"/api/v1/admin/datasources/{uuid.uuid4()}",
            headers=headers_plat,
            json={"host": "none"},
        ).status_code
        == 404
    )


def test_datasource_test_endpoint_handles_success_readonly_violation_and_driver_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _settings()
    ds_store = _FakeDatasourceStore(cfg)
    pool_mgr = _FakePoolManager()
    _, client = _build_admin_test_app(
        settings=cfg,
        datasource_store=ds_store,
        pool_manager=pool_mgr,
    )
    headers_a = _auth_headers(tenant_id="tenant-a", roles=["admin"])
    headers_b = _auth_headers(tenant_id="tenant-b", roles=["admin"])

    ds_id = client.post(
        "/api/v1/admin/datasources",
        headers=headers_a,
        json={
            "name": "ds_probe",
            "dialect": "postgresql",
            "host": "db.internal",
            "port": 5432,
            "database_name": "wh",
            "username": "ro",
            "password": "secret-probe-password",
        },
    ).json()["id"]

    # Cross-tenant -> 403, missing -> 404
    assert (
        client.post(f"/api/v1/admin/datasources/{ds_id}/test", headers=headers_b).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/admin/datasources/{uuid.uuid4()}/test", headers=headers_a
        ).status_code
        == 404
    )

    seen_calls: list[dict[str, Any]] = []

    async def _fake_probe_ok(datasource: DatasourceRecord, **kwargs: Any) -> ConnectionTestResult:
        seen_calls.append({"datasource": datasource, **kwargs})
        return ConnectionTestResult(
            ok=True,
            latency_ms=4.2,
            read_only=True,
            grants=["SELECT ON ALL TABLES"],
        )

    monkeypatch.setattr(
        "semantic_layer.api.admin_router.test_datasource_connection",
        _fake_probe_ok,
    )
    ok_resp = client.post(f"/api/v1/admin/datasources/{ds_id}/test", headers=headers_a)
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {
        "ok": True,
        "latency_ms": 4.2,
        "read_only": True,
        "grants": ["SELECT ON ALL TABLES"],
        "error": None,
    }
    assert seen_calls[0]["password"] == "secret-probe-password"
    assert seen_calls[0]["timeout_sec"] == 5.0

    async def _fake_probe_rw(*args: Any, **kwargs: Any) -> ConnectionTestResult:
        raise ReadOnlyViolation("Datasource credentials are not read-only")

    monkeypatch.setattr(
        "semantic_layer.api.admin_router.test_datasource_connection",
        _fake_probe_rw,
    )
    rw_resp = client.post(f"/api/v1/admin/datasources/{ds_id}/test", headers=headers_a)
    assert rw_resp.status_code == 422
    assert rw_resp.json()["detail"]["error_code"] == "WAREHOUSE_READONLY_VIOLATION"

    async def _fake_probe_timeout(*args: Any, **kwargs: Any) -> ConnectionTestResult:
        raise TimeoutError("connect timed out secret-probe-password")

    monkeypatch.setattr(
        "semantic_layer.api.admin_router.test_datasource_connection",
        _fake_probe_timeout,
    )
    err_resp = client.post(f"/api/v1/admin/datasources/{ds_id}/test", headers=headers_a)
    assert err_resp.status_code == 502
    assert "secret-probe-password" not in err_resp.text


def test_datasource_crawl_endpoint_enforces_tenant_and_validates_schemas() -> None:
    cfg = _settings()
    ds_store = _FakeDatasourceStore(cfg)
    crawler = _FakeSchemaCrawler()
    _, client = _build_admin_test_app(
        settings=cfg,
        datasource_store=ds_store,
        pool_manager=_FakePoolManager(),
        schema_crawler=crawler,
    )
    headers_a = _auth_headers(tenant_id="tenant-a", roles=["admin"])
    headers_b = _auth_headers(tenant_id="tenant-b", roles=["admin"])

    ds_id = client.post(
        "/api/v1/admin/datasources",
        headers=headers_a,
        json={
            "name": "ds_crawl",
            "dialect": "postgresql",
            "host": "db.internal",
            "port": 5432,
            "database_name": "wh",
            "username": "ro",
            "password": "pw",
        },
    ).json()["id"]

    assert (
        client.post(
            f"/api/v1/admin/datasources/{ds_id}/crawl",
            headers=headers_b,
            json={"schemas": ["public"]},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/admin/datasources/{uuid.uuid4()}/crawl",
            headers=headers_a,
            json={"schemas": ["public"]},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/admin/datasources/{ds_id}/crawl",
            headers=headers_a,
            json={"schemas": ["  ", ""]},
        ).status_code
        == 422
    )

    resp = client.post(
        f"/api/v1/admin/datasources/{ds_id}/crawl",
        headers=headers_a,
        json={"schemas": ["public", "analytics"]},
    )
    assert resp.status_code == 200
    assert resp.json()["tables_crawled"] == 2
    assert crawler.calls == [("ds_crawl", ["public", "analytics"])]


def test_model_validate_publish_put_and_export_endpoints() -> None:
    cfg = _settings()
    publisher = _FakeModelPublisher()
    ir_cache = _FakeIRCache()
    _, client = _build_admin_test_app(
        settings=cfg,
        model_publisher=publisher,
        ir_cache=ir_cache,
    )
    headers_a = _auth_headers(tenant_id="tenant-a", user_id="alice", roles=["admin"])
    headers_b = _auth_headers(tenant_id="tenant-b", user_id="bob", roles=["admin"])
    headers_plat = _auth_headers(tenant_id="ops", user_id="root", roles=["platform_admin"])

    # Validate invalid -> returns valid=False with line numbers
    bad_val = client.post(
        "/api/v1/admin/models/sales/validate",
        headers=headers_a,
        json={"files": {"domain.yaml": "broken: true"}},
    )
    assert bad_val.status_code == 200
    assert bad_val.json()["valid"] is False
    assert bad_val.json()["issues"][0]["line"] == 19

    # Publish validation error -> 422 with line-numbered issues
    bad_pub = client.post(
        "/api/v1/admin/models/sales/publish",
        headers=headers_a,
        json={"files": {"domain.yaml": "broken: true"}},
    )
    assert bad_pub.status_code == 422
    assert bad_pub.json()["issues"][0]["line"] == 19

    # Publish foreign tenant_id by tenant admin -> 403
    foreign_pub = client.post(
        "/api/v1/admin/models/sales/publish",
        headers=headers_a,
        json={
            "files": {"domain.yaml": _valid_domain_yaml()},
            "tenant_id": "tenant-b",
        },
    )
    assert foreign_pub.status_code == 403

    # Missing datasource -> 404
    publisher.missing_datasource_domains.add("missing_ds_domain")
    missing_ds_pub = client.post(
        "/api/v1/admin/models/missing_ds_domain/publish",
        headers=headers_a,
        json={"files": {"domain.yaml": _valid_domain_yaml("missing_ds_domain")}},
    )
    assert missing_ds_pub.status_code == 404

    # POST publish succeeds even when ir_cache.refresh() raises (best-effort)
    ir_cache.fail_refresh = True
    pub_post = client.post(
        "/api/v1/admin/models/sales/publish",
        headers=headers_a,
        json={"files": {"domain.yaml": _valid_domain_yaml()}},
    )
    assert pub_post.status_code == 200, pub_post.text
    assert pub_post.json()["version_num"] == 1
    assert pub_post.json()["checksum_sha256"] == "sha256-sales-v1"
    assert ir_cache.refresh_calls == 1

    # PUT publish alias bumps version
    ir_cache.fail_refresh = False
    pub_put = client.put(
        "/api/v1/admin/models/sales/publish",
        headers=headers_a,
        json={"files": {"domain.yaml": _valid_domain_yaml()}},
    )
    assert pub_put.status_code == 200
    assert pub_put.json()["version_num"] == 2
    assert ir_cache.refresh_calls == 2

    # Export: 404 on unknown domain, 403 for foreign tenant, 200 for owner & platform_admin
    assert (
        client.get("/api/v1/admin/models/unknown/export", headers=headers_a).status_code == 404
    )
    assert (
        client.get("/api/v1/admin/models/sales/export", headers=headers_b).status_code == 403
    )

    exp_a = client.get("/api/v1/admin/models/sales/export", headers=headers_a)
    assert exp_a.status_code == 200
    assert exp_a.json()["domain"] == "sales"
    assert exp_a.json()["version_num"] == 2
    assert "domain.yaml" in exp_a.json()["files"]

    exp_plat = client.get("/api/v1/admin/models/sales/export", headers=headers_plat)
    assert exp_plat.status_code == 200


def test_audit_queries_endpoint_enforces_tenant_isolation_and_sql_masking() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    entries = [
        AuditLogEntry(
            query_id="qry-a1",
            trace_id="tr-a1",
            tenant_id="tenant-a",
            user_id="user-1",
            tool_name="execute_semantic_query",
            domain_name="sales",
            datasource_name="pg_a",
            request_dsl={"domain": "sales"},
            compiled_sql="SELECT 1 FROM orders",
            status="success",
            compile_ms=10,
            exec_ms=20,
            row_count=1,
            is_truncated=False,
            created_at=now,
        ),
        AuditLogEntry(
            query_id="qry-b1",
            trace_id="tr-b1",
            tenant_id="tenant-b",
            user_id="user-2",
            tool_name="execute_semantic_query",
            domain_name="finance",
            datasource_name="pg_b",
            request_dsl={"domain": "finance"},
            compiled_sql="SELECT 2 FROM ledger",
            status="timeout",
            error_code="QUERY_TIMEOUT",
            compile_ms=5,
            exec_ms=30000,
            row_count=0,
            is_truncated=False,
            created_at=now - timedelta(hours=1),
        ),
    ]
    audit_store = _FakeAuditQueryStore(entries)
    _, client = _build_admin_test_app(
        settings=_settings(),
        audit_query_store=audit_store,
    )

    # Tenant admin with hide_sql_roles -> only tenant-a, compiled_sql masked
    masked_headers = _auth_headers(
        tenant_id="tenant-a",
        roles=["admin", "masked_admin"],
    )
    resp_masked = client.get(
        "/api/v1/admin/audit/queries",
        headers=masked_headers,
        params={"tenant_id": "tenant-b", "limit": 10, "offset": 0},
    )
    assert resp_masked.status_code == 200
    data_masked = resp_masked.json()
    assert data_masked["total"] == 1
    assert [item["query_id"] for item in data_masked["items"]] == ["qry-a1"]
    assert data_masked["items"][0]["compiled_sql"] is None

    # Platform admin without hide_sql_roles -> sees all and sees compiled_sql
    plat_headers = _auth_headers(tenant_id="ops", roles=["platform_admin"])
    resp_plat = client.get(
        "/api/v1/admin/audit/queries",
        headers=plat_headers,
        params={"status": "timeout", "user_id": "user-2"},
    )
    assert resp_plat.status_code == 200
    data_plat = resp_plat.json()
    assert data_plat["total"] == 1
    assert data_plat["items"][0]["query_id"] == "qry-b1"
    assert data_plat["items"][0]["compiled_sql"] == "SELECT 2 FROM ledger"


# ---------------------------------------------------------------------------
# semanticctl CLI Tests
# ---------------------------------------------------------------------------


def test_semanticctl_db_migrate_maintain_and_rotate_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()
    events: list[tuple[str, Any]] = []

    class _FakeMetadataDB:
        def __init__(self, dsn: str, **kwargs: Any) -> None:
            events.append(("db_init", dsn))

        async def open(self) -> None:
            events.append(("db_open", None))

        async def close(self) -> None:
            events.append(("db_close", None))

    class _FakeMigrationRunner:
        def __init__(self, db: Any) -> None:
            events.append(("runner_init", type(db).__name__))

        async def apply_pending(self) -> list[str]:
            events.append(("apply_pending", None))
            return ["001_initial_schema", "002_extra"]

        async def ensure_monthly_partitions(
            self, months_ahead: int = 2, now: Any = None
        ) -> list[str]:
            events.append(("ensure_partitions", months_ahead))
            return ["query_audit_logs_2026_12", "query_audit_logs_2027_01"]

        async def drop_expired_partitions(
            self, retention_days: int = 30, now: Any = None
        ) -> list[str]:
            events.append(("drop_partitions", retention_days))
            return ["query_audit_logs_2026_10"]

    class _FakeDatasourceStoreCLI:
        def __init__(self, db: Any, cipher: Any) -> None:
            events.append(("ds_store_init", cipher.active_kid))

        async def rotate_keys(self) -> int:
            events.append(("rotate_keys", None))
            return 4

    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://u:p@localhost:5432/meta")
    monkeypatch.setenv("SL_MASTER_KEY", _MASTER_KEY_B64)
    monkeypatch.setenv("SL_MASTER_KEY_ID", "v2")
    monkeypatch.setattr(semanticctl, "MetadataDB", _FakeMetadataDB)
    monkeypatch.setattr(semanticctl, "MigrationRunner", _FakeMigrationRunner)
    monkeypatch.setattr(semanticctl, "PostgresDatasourceStore", _FakeDatasourceStoreCLI)

    res_migrate = runner.invoke(semanticctl.app, ["db", "migrate"])
    assert res_migrate.exit_code == 0, res_migrate.stdout
    assert "001_initial_schema" in res_migrate.stdout
    assert ("apply_pending", None) in events
    assert ("ensure_partitions", 2) in events
    assert ("db_open", None) in events
    assert ("db_close", None) in events

    events.clear()
    res_maintain = runner.invoke(
        semanticctl.app, ["db", "maintain", "--retention-days", "14"]
    )
    assert res_maintain.exit_code == 0, res_maintain.stdout
    assert ("drop_partitions", 14) in events
    assert "query_audit_logs_2026_12" in res_maintain.stdout
    assert "query_audit_logs_2026_10" in res_maintain.stdout

    events.clear()
    res_rotate = runner.invoke(semanticctl.app, ["rotate-keys"])
    assert res_rotate.exit_code == 0, res_rotate.stdout
    assert ("ds_store_init", "v2") in events
    assert ("rotate_keys", None) in events
    assert "4" in res_rotate.stdout


def test_semanticctl_apply_export_and_crawl_via_httpx_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    captured_requests: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured_requests.append(
            (request.method, request.url.path, dict(request.headers), body)
        )
        if request.url.path == "/api/v1/admin/models/sales/publish":
            return httpx.Response(
                200,
                json={
                    "domain": "sales",
                    "version_id": "ver-1",
                    "version_num": 3,
                    "checksum_sha256": "abc123",
                    "assets_indexed": 4,
                    "warnings": [],
                },
            )
        if request.url.path == "/api/v1/admin/models/bad_domain/publish":
            return httpx.Response(422, json={"valid": False, "issues": [{"line": 5}]})
        if request.url.path == "/api/v1/admin/models/sales/export":
            return httpx.Response(
                200,
                json={
                    "domain": "sales",
                    "version_num": 3,
                    "checksum_sha256": "abc123",
                    "tenant_id": "tenant-a",
                    "files": {"domain.yaml": _valid_domain_yaml()},
                },
            )
        if request.url.path == "/api/v1/admin/models/sales_multi/export":
            return httpx.Response(
                200,
                json={
                    "domain": "sales_multi",
                    "version_num": 1,
                    "checksum_sha256": "def456",
                    "tenant_id": "tenant-a",
                    "files": {
                        "domain.yaml": 'version: "1.0"\ndomain: sales_multi\n',
                        "entities/orders.yaml": "entities: []\n",
                    },
                },
            )
        if request.url.path == "/api/v1/admin/datasources/ds-uuid-1/crawl":
            return httpx.Response(
                200,
                json={
                    "datasource_id": "ds-uuid-1",
                    "tables_crawled": 2,
                    "snapshots": [],
                },
            )
        return httpx.Response(404, json={"detail": "Not found"})

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        semanticctl,
        "http_client_factory",
        lambda base_url, headers: httpx.Client(
            base_url=base_url,
            headers=headers,
            transport=transport,
        ),
    )

    bundle_dir = tmp_path / "sales_bundle"
    bundle_dir.mkdir()
    (bundle_dir / "domain.yaml").write_text(_valid_domain_yaml(), encoding="utf-8")

    # apply with --token
    res_apply = runner.invoke(
        semanticctl.app,
        [
            "apply",
            "sales",
            str(bundle_dir),
            "--server-url",
            "http://api.test",
            "--token",
            "tok-cli-1",
        ],
    )
    assert res_apply.exit_code == 0, res_apply.stdout
    assert "sha256" in res_apply.stdout or "abc123" in res_apply.stdout
    method, path, headers, body = captured_requests[-1]
    assert method == "POST"
    assert path == "/api/v1/admin/models/sales/publish"
    assert headers.get("authorization") == "Bearer tok-cli-1"
    assert "domain.yaml" in body["files"]

    # apply non-2xx exits non-zero
    res_apply_err = runner.invoke(
        semanticctl.app,
        ["apply", "bad_domain", str(bundle_dir), "--token", "tok-cli-1"],
    )
    assert res_apply_err.exit_code == 1

    # export single file using SL_ADMIN_TOKEN envvar
    monkeypatch.setenv("SL_ADMIN_TOKEN", "tok-env-2")
    out_single = tmp_path / "out_single.yaml"
    res_export = runner.invoke(
        semanticctl.app,
        ["export", "sales", "--out", str(out_single)],
    )
    assert res_export.exit_code == 0, res_export.stdout
    assert out_single.read_text(encoding="utf-8") == _valid_domain_yaml()
    assert captured_requests[-1][2].get("authorization") == "Bearer tok-env-2"

    # export multi-file bundle to directory
    out_dir = tmp_path / "exported_multi"
    res_export_multi = runner.invoke(
        semanticctl.app,
        ["export", "sales_multi", "--out", str(out_dir)],
    )
    assert res_export_multi.exit_code == 0, res_export_multi.stdout
    assert (out_dir / "domain.yaml").is_file()
    assert (out_dir / "entities" / "orders.yaml").is_file()

    # export 404 exits non-zero
    assert (
        runner.invoke(semanticctl.app, ["export", "missing", "--out", str(out_single)]).exit_code
        == 1
    )

    # crawl succeeds and sends schemas list
    res_crawl = runner.invoke(
        semanticctl.app,
        ["crawl", "ds-uuid-1", "--schema", "public", "--schema", "dw"],
    )
    assert res_crawl.exit_code == 0, res_crawl.stdout
    assert "tables_crawled" in res_crawl.stdout
    method, path, headers, body = captured_requests[-1]
    assert method == "POST"
    assert path == "/api/v1/admin/datasources/ds-uuid-1/crawl"
    assert headers.get("authorization") == "Bearer tok-env-2"
    assert body == {"schemas": ["public", "dw"]}

    # crawl 404 exits non-zero
    assert (
        runner.invoke(
            semanticctl.app, ["crawl", "missing-ds", "--schema", "public"]
        ).exit_code
        == 1
    )
