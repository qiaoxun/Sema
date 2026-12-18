from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Self
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from semantic_layer.auth.context import CallerContext, verify_jwt_token
from semantic_layer.auth.crypto import CredentialCipher
from semantic_layer.cli.semanticctl import app as cli_app
from semantic_layer.config import Settings, resolve_cors_allowed_origins
from semantic_layer.main import create_app
from semantic_layer.storage.crawler import (
    CrawledColumnSpec,
    SchemaCrawler,
    StoredTableSnapshot,
)
from semantic_layer.storage.datasources import (
    DatasourceCreateInput,
    DatasourceRecord,
    compute_config_hash,
)
from semantic_layer.storage.publisher import (
    DomainNotFoundError,
    DomainSummary,
    DomainTenantForbiddenError,
    ModelPublisher,
    ModelVersionSummary,
    PublishResult,
)

_JWT_SECRET = "ui-support-test-jwt-secret-at-least-32-bytes"
_MASTER_KEY_B64 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _settings(**overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "meta_db_dsn": "postgresql://user:pass@localhost:5432/meta",
        "master_key": _MASTER_KEY_B64,
        "jwt_secret": _JWT_SECRET,
        "admin_roles": ("admin", "semantic_admin"),
        "platform_admin_roles": ("platform_admin",),
        "hide_sql_roles": ("masked_analyst",),
        "unbounded_scan_roles": ("power_analyst",),
        "mcp_allowed_hosts": ["testserver", "localhost", "localhost:*"],
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


def _bearer_headers(
    *,
    tenant_id: str = "tenant-a",
    user_id: str = "alice",
    roles: list[str] | tuple[str, ...] = ("admin",),
    org_scopes: list[str] | tuple[str, ...] = (),
    trace_id: str | None = None,
) -> dict[str, str]:
    runner = CliRunner()
    args = [
        "dev-token",
        "--tenant-id",
        tenant_id,
        "--user-id",
        user_id,
        "--secret",
        _JWT_SECRET,
    ]
    for role in roles:
        args.extend(["--roles", role])
    for scope in org_scopes:
        args.extend(["--org-scopes", scope])
    result = runner.invoke(cli_app, args)
    assert result.exit_code == 0, result.output
    token = result.stdout.strip()
    headers = {"Authorization": f"Bearer {token}"}
    if trace_id is not None:
        headers["X-Trace-Id"] = trace_id
    return headers


# ---------------------------------------------------------------------------
# In-memory fakes for storage & admin router unit tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeCursor:
    db: _FakeMetaDB
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(sql.split())
        self.db.executed.append((normalized, params))

        if "FROM schema_snapshots" in normalized:
            ds_id = params[0]
            schema_filter = params[1] if len(params) > 1 else None
            rows = [
                (
                    row["schema_name"],
                    row["table_name"],
                    row["table_comment"],
                    row["columns_json"],
                    row["partition_info"],
                    row["crawled_at"],
                )
                for row in self.db.snapshots
                if row["datasource_id"] == ds_id
                and (schema_filter is None or row["schema_name"] == schema_filter)
            ]
            rows.sort(key=lambda item: (item[0], item[1]))
            self._rows = rows
            return

        if "FROM domains d" in normalized and "LEFT JOIN model_versions mv" in normalized:
            rows = []
            for dom in sorted(self.db.domains, key=lambda d: d["name"]):
                ds_name = self.db.datasource_names.get(dom["datasource_id"])
                mv = self.db.versions_by_id.get(dom["published_version_id"])
                rows.append(
                    (
                        dom["name"],
                        dom["display_name"],
                        dom["tenant_id"],
                        dom["datasource_id"],
                        ds_name,
                        dom["published_version_id"],
                        mv["version_num"] if mv else None,
                        mv["checksum_sha256"] if mv else None,
                        dom["updated_at"],
                    )
                )
            self._rows = rows
            return

        if normalized.startswith("SELECT id FROM domains WHERE name = %s"):
            name = params[0]
            match = next((d for d in self.db.domains if d["name"] == name), None)
            self._rows = [(match["id"],)] if match is not None else []
            return

        if "FROM model_versions" in normalized and "WHERE domain_id = %s" in normalized:
            domain_id = params[0]
            matches = [
                (
                    mv["id"],
                    mv["version_num"],
                    mv["status"],
                    mv["checksum_sha256"],
                    mv["created_by"],
                    mv["published_at"],
                    mv["created_at"],
                )
                for mv in self.db.versions_by_id.values()
                if mv["domain_id"] == domain_id
            ]
            matches.sort(key=lambda item: item[1], reverse=True)
            self._rows = matches
            return

        raise AssertionError(f"Unhandled SQL in test fake: {normalized}")

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class _FakeConnection:
    db: _FakeMetaDB

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(db=self.db)


@dataclass
class _FakePool:
    db: _FakeMetaDB

    @asynccontextmanager
    async def connection(self):
        yield _FakeConnection(db=self.db)


@dataclass
class _FakeMetaDB:
    snapshots: list[dict[str, Any]] = field(default_factory=list)
    domains: list[dict[str, Any]] = field(default_factory=list)
    datasource_names: dict[UUID, str] = field(default_factory=dict)
    versions_by_id: dict[UUID, dict[str, Any]] = field(default_factory=dict)
    executed: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.pool = _FakePool(db=self)


class _DummyPoolManager:
    async def resolve_adapter(self, datasource_name: str) -> Any:
        raise NotImplementedError


class _FakeDatasourceStore:
    def __init__(self, settings: Settings) -> None:
        self._cipher = CredentialCipher.from_settings(settings)
        self._records: dict[UUID, DatasourceRecord] = {}

    async def add(self, data: DatasourceCreateInput) -> DatasourceRecord:
        ds_id = uuid.uuid4()
        encrypted_secret, secret_kid = self._cipher.encrypt(
            data.password.get_secret_value(), str(ds_id)
        )
        now = datetime.now(UTC)
        record = DatasourceRecord(
            id=ds_id,
            name=data.name,
            tenant_id=data.tenant_id,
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
            config_hash=compute_config_hash(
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
            ),
            created_at=now,
            updated_at=now,
        )
        self._records[ds_id] = record
        return record

    async def get_by_id(self, datasource_id: UUID | str) -> DatasourceRecord | None:
        ds_id = datasource_id if isinstance(datasource_id, UUID) else UUID(str(datasource_id))
        return self._records.get(ds_id)


@dataclass
class _FakeSchemaCrawler:
    snapshots_by_ds: dict[UUID, list[StoredTableSnapshot]] = field(default_factory=dict)
    calls: list[tuple[UUID, str | None]] = field(default_factory=list)

    async def list_snapshots(
        self, datasource_id: UUID, *, schema_name: str | None = None
    ) -> list[StoredTableSnapshot]:
        self.calls.append((datasource_id, schema_name))
        items = self.snapshots_by_ds.get(datasource_id, [])
        if schema_name:
            return [item for item in items if item.schema_name == schema_name]
        return list(items)


@dataclass
class _FakeModelPublisher:
    domains: list[DomainSummary] = field(default_factory=list)
    versions: dict[str, list[ModelVersionSummary]] = field(default_factory=dict)

    async def list_domains(self, *, tenant_id: str | None = None) -> list[DomainSummary]:
        if tenant_id is None:
            return list(self.domains)
        return [
            item
            for item in self.domains
            if item.tenant_id == tenant_id
        ]

    async def list_versions(self, domain: str) -> list[ModelVersionSummary]:
        if domain not in self.versions:
            raise DomainNotFoundError(f"Domain '{domain}' was not found.")
        return list(self.versions[domain])

    async def publish(
        self,
        domain: str,
        files: dict[str, str],
        *,
        created_by: str,
        tenant_id: str | None = None,
        datasource_id: uuid.UUID | None = None,
    ) -> PublishResult:
        _ = files, created_by, datasource_id
        existing = next((d for d in self.domains if d.domain == domain), None)
        resolved = tenant_id or "default"
        if existing is not None and existing.tenant_id != resolved:
            raise DomainTenantForbiddenError(
                f"Domain '{domain}' belongs to another tenant."
            )
        if existing is None:
            self.domains.append(
                DomainSummary(
                    domain=domain,
                    tenant_id=resolved,
                    datasource_id=uuid.uuid4(),
                    version_num=1,
                )
            )
        return PublishResult(
            domain=domain,
            version_id=str(uuid.uuid4()),
            version_num=1,
            checksum_sha256="sha-pub",
            assets_indexed=1,
        )


# ---------------------------------------------------------------------------
# 1. Config: cors_allowed_origins & lazy resolution
# ---------------------------------------------------------------------------


def test_config_cors_allowed_origins_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = _settings()
    assert defaults.cors_allowed_origins == (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
    )

    monkeypatch.setenv(
        "SL_CORS_ALLOWED_ORIGINS",
        "https://console.example.com, https://admin.example.com",
    )
    assert resolve_cors_allowed_origins() == (
        "https://console.example.com",
        "https://admin.example.com",
    )

    monkeypatch.setenv("SL_CORS_ALLOWED_ORIGINS", '["https://json.example.com"]')
    assert resolve_cors_allowed_origins() == ("https://json.example.com",)

    monkeypatch.setenv("SL_CORS_ALLOWED_ORIGINS", "")
    assert resolve_cors_allowed_origins() == ()


# ---------------------------------------------------------------------------
# 2 & 3. Auth Router (/api/v1/auth/me) & CORSMiddleware in main.py
# ---------------------------------------------------------------------------


def test_auth_me_endpoint_and_cors_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_META_DB_DSN", raising=False)
    monkeypatch.delenv("SL_MASTER_KEY", raising=False)
    default_app = create_app()
    default_client = TestClient(default_app)
    preflight_default = default_client.options(
        "/api/v1/auth/me",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )
    assert preflight_default.status_code == 200
    assert (
        preflight_default.headers.get("access-control-allow-origin")
        == "http://localhost:5173"
    )
    assert preflight_default.headers.get("access-control-allow-credentials") == "true"

    cfg = _settings(cors_allowed_origins=("https://console.example.com",))
    app = create_app(settings=cfg)
    client = TestClient(app)

    # Unauthenticated -> 401
    unauth = client.get("/api/v1/auth/me")
    assert unauth.status_code == 401

    # CORS headers echoed for allowed origin & exposed X-Trace-Id, rejected for unlisted
    cors_ok = client.get(
        "/api/v1/auth/me",
        headers={
            **_bearer_headers(
                tenant_id="tenant-a",
                user_id="analyst-1",
                roles=("masked_analyst", "power_analyst"),
                org_scopes=("org-east",),
                trace_id="tr_custom_123",
            ),
            "Origin": "https://console.example.com",
        },
    )
    assert cors_ok.status_code == 200
    assert cors_ok.headers.get("access-control-allow-origin") == "https://console.example.com"
    assert cors_ok.headers.get("access-control-allow-credentials") == "true"
    assert "X-Trace-Id" in cors_ok.headers.get("access-control-expose-headers", "")
    assert cors_ok.headers.get("x-trace-id") == "tr_custom_123"
    assert cors_ok.json() == {
        "tenant_id": "tenant-a",
        "user_id": "analyst-1",
        "roles": ["masked_analyst", "power_analyst"],
        "org_scopes": ["org-east"],
        "allow_unbounded_partition_scan": True,
        "can_view_compiled_sql": False,
        "trace_id": "tr_custom_123",
        "is_admin": False,
        "is_platform_admin": False,
        "must_change_password": False,
    }

    # Tenant admin
    admin_resp = client.get(
        "/api/v1/auth/me",
        headers=_bearer_headers(tenant_id="tenant-a", user_id="admin-1", roles=("admin",)),
    )
    assert admin_resp.status_code == 200
    admin_body = admin_resp.json()
    assert admin_body["is_admin"] is True
    assert admin_body["is_platform_admin"] is False
    assert admin_body["can_view_compiled_sql"] is True
    assert admin_body["allow_unbounded_partition_scan"] is False

    # Platform admin
    plat_resp = client.get(
        "/api/v1/auth/me",
        headers=_bearer_headers(
            tenant_id="ops", user_id="root-1", roles=("platform_admin",)
        ),
    )
    assert plat_resp.status_code == 200
    plat_body = plat_resp.json()
    assert plat_body["is_admin"] is True
    assert plat_body["is_platform_admin"] is True

    # Disallowed origin is not echoed
    cors_bad = client.get(
        "/api/v1/auth/me",
        headers={
            **_bearer_headers(roles=("admin",)),
            "Origin": "https://evil.example.com",
        },
    )
    assert cors_bad.status_code == 200
    assert "access-control-allow-origin" not in cors_bad.headers


# ---------------------------------------------------------------------------
# 4. SchemaCrawler.list_snapshots
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schema_crawler_list_snapshots() -> None:
    ds_id = uuid.uuid4()
    other_ds_id = uuid.uuid4()
    now = datetime(2026, 12, 17, 1, 0, tzinfo=UTC)
    db = _FakeMetaDB(
        snapshots=[
            {
                "datasource_id": ds_id,
                "schema_name": "public",
                "table_name": "orders",
                "table_comment": "Order facts",
                "columns_json": json.dumps(
                    [
                        {
                            "name": "order_id",
                            "type": "bigint",
                            "nullable": False,
                            "comment": "PK",
                            "is_pk": True,
                        }
                    ]
                ),
                "partition_info": json.dumps({"type": "RANGE", "columns": ["created_at"]}),
                "crawled_at": now,
            },
            {
                "datasource_id": ds_id,
                "schema_name": "analytics",
                "table_name": "daily_sales",
                "table_comment": None,
                "columns_json": [
                    {
                        "name": "dt",
                        "type": "date",
                        "nullable": False,
                        "comment": None,
                        "is_pk": False,
                    }
                ],
                "partition_info": None,
                "crawled_at": now,
            },
            {
                "datasource_id": other_ds_id,
                "schema_name": "public",
                "table_name": "ignored",
                "table_comment": None,
                "columns_json": [],
                "partition_info": None,
                "crawled_at": now,
            },
        ]
    )
    crawler = SchemaCrawler(db, _DummyPoolManager())  # type: ignore[arg-type]

    all_snaps = await crawler.list_snapshots(ds_id)
    assert len(all_snaps) == 2
    assert isinstance(all_snaps[0], StoredTableSnapshot)
    assert [(s.schema_name, s.table_name) for s in all_snaps] == [
        ("analytics", "daily_sales"),
        ("public", "orders"),
    ]
    assert all_snaps[1].columns_json[0].is_pk is True
    assert all_snaps[1].partition_info == {"type": "RANGE", "columns": ["created_at"]}
    assert all_snaps[1].crawled_at == now

    filtered = await crawler.list_snapshots(ds_id, schema_name="public")
    assert len(filtered) == 1
    assert filtered[0].table_name == "orders"


# ---------------------------------------------------------------------------
# 5. ModelPublisher.list_domains & list_versions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_model_publisher_list_domains_and_versions() -> None:
    ds_id = uuid.uuid4()
    now = datetime(2026, 12, 17, 1, 0, tzinfo=UTC)
    dom_a_id = uuid.uuid4()
    dom_b_id = uuid.uuid4()
    dom_global_id = uuid.uuid4()
    dom_restricted_id = uuid.uuid4()

    ver_a1 = uuid.uuid4()
    ver_a2 = uuid.uuid4()
    ver_b1 = uuid.uuid4()
    ver_g1 = uuid.uuid4()
    ver_r1 = uuid.uuid4()

    db = _FakeMetaDB(
        datasource_names={ds_id: "prod_pg"},
        domains=[
            {
                "id": dom_a_id,
                "name": "sales_a",
                "display_name": "Sales A",
                "tenant_id": "tenant-a",
                "datasource_id": ds_id,
                "published_version_id": ver_a2,
                "updated_at": now,
            },
            {
                "id": dom_b_id,
                "name": "sales_b",
                "display_name": "Sales B",
                "tenant_id": "tenant-b",
                "datasource_id": ds_id,
                "published_version_id": ver_b1,
                "updated_at": now,
            },
            {
                "id": dom_global_id,
                "name": "shared_global",
                "display_name": "Shared Global",
                "tenant_id": None,
                "datasource_id": ds_id,
                "published_version_id": ver_g1,
                "updated_at": now,
            },
            {
                "id": dom_restricted_id,
                "name": "shared_b_only",
                "display_name": "Shared B Only",
                "tenant_id": None,
                "datasource_id": ds_id,
                "published_version_id": ver_r1,
                "updated_at": now,
            },
        ],
        versions_by_id={
            ver_a1: {
                "id": ver_a1,
                "domain_id": dom_a_id,
                "version_num": 1,
                "status": "archived",
                "checksum_sha256": "sha-a1",
                "created_by": "alice",
                "published_at": now - timedelta(hours=1),
                "created_at": now - timedelta(hours=1),
            },
            ver_a2: {
                "id": ver_a2,
                "domain_id": dom_a_id,
                "version_num": 2,
                "status": "published",
                "checksum_sha256": "sha-a2",
                "created_by": "alice",
                "published_at": now,
                "created_at": now,
            },
            ver_b1: {
                "id": ver_b1,
                "domain_id": dom_b_id,
                "version_num": 1,
                "status": "published",
                "checksum_sha256": "sha-b1",
                "created_by": "bob",
                "published_at": now,
                "created_at": now,
            },
            ver_g1: {
                "id": ver_g1,
                "domain_id": dom_global_id,
                "version_num": 1,
                "status": "published",
                "checksum_sha256": "sha-g1",
                "created_by": "root",
                "published_at": now,
                "created_at": now,
            },
            ver_r1: {
                "id": ver_r1,
                "domain_id": dom_restricted_id,
                "version_num": 1,
                "status": "published",
                "checksum_sha256": "sha-r1",
                "created_by": "root",
                "published_at": now,
                "created_at": now,
            },
        },
    )
    publisher = ModelPublisher(db)  # type: ignore[arg-type]

    all_domains = await publisher.list_domains()
    assert [d.domain for d in all_domains] == [
        "sales_a",
        "sales_b",
        "shared_b_only",
        "shared_global",
    ]
    assert all_domains[0].datasource_name == "prod_pg"
    assert all_domains[0].version_num == 2

    tenant_a_domains = await publisher.list_domains(tenant_id="tenant-a")
    assert [d.domain for d in tenant_a_domains] == ["sales_a"]

    tenant_b_domains = await publisher.list_domains(tenant_id="tenant-b")
    assert [d.domain for d in tenant_b_domains] == ["sales_b"]

    versions = await publisher.list_versions("sales_a")
    assert [v.version_num for v in versions] == [2, 1]
    assert [v.status for v in versions] == ["published", "archived"]

    with pytest.raises(DomainNotFoundError):
        await publisher.list_versions("missing_domain")


# ---------------------------------------------------------------------------
# 6. Admin Router read endpoints (/snapshots, /models, /models/{domain}/versions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_router_snapshots_models_and_versions_endpoints() -> None:
    cfg = _settings()
    ds_store = _FakeDatasourceStore(cfg)
    ds_a = await ds_store.add(
        DatasourceCreateInput(
            name="pg_a",
            dialect="postgresql",
            host="db-a.local",
            port=5432,
            database_name="sales",
            username="ro",
            password="secret",
            tenant_id="tenant-a",
        )
    )
    ds_b = await ds_store.add(
        DatasourceCreateInput(
            name="pg_b",
            dialect="postgresql",
            host="db-b.local",
            port=5432,
            database_name="sales",
            username="ro",
            password="secret",
            tenant_id="tenant-b",
        )
    )
    now = datetime(2026, 12, 17, 1, 0, tzinfo=UTC)
    crawler = _FakeSchemaCrawler(
        snapshots_by_ds={
            ds_a.id: [
                StoredTableSnapshot(
                    schema_name="analytics",
                    table_name="events",
                    columns_json=[
                        CrawledColumnSpec(name="id", type="bigint", nullable=False, is_pk=True)
                    ],
                    crawled_at=now,
                ),
                StoredTableSnapshot(
                    schema_name="public",
                    table_name="orders",
                    columns_json=[
                        CrawledColumnSpec(name="order_id", type="text", nullable=False, is_pk=True)
                    ],
                    crawled_at=now,
                ),
            ]
        }
    )
    ver_a_id = uuid.uuid4()
    ver_b_id = uuid.uuid4()
    ver_g_id = uuid.uuid4()
    publisher = _FakeModelPublisher(
        domains=[
            DomainSummary(
                domain="sales_a",
                display_name="Sales A",
                tenant_id="tenant-a",
                datasource_id=ds_a.id,
                datasource_name="pg_a",
                published_version_id=ver_a_id,
                version_num=1,
                checksum_sha256="sha-a",
                updated_at=now,
            ),
            DomainSummary(
                domain="sales_b",
                display_name="Sales B",
                tenant_id="tenant-b",
                datasource_id=ds_b.id,
                datasource_name="pg_b",
                published_version_id=ver_b_id,
                version_num=1,
                checksum_sha256="sha-b",
                updated_at=now,
            ),
            DomainSummary(
                domain="shared_a",
                display_name="Shared A",
                tenant_id="tenant-a",
                datasource_id=ds_a.id,
                datasource_name="pg_a",
                published_version_id=ver_g_id,
                version_num=1,
                checksum_sha256="sha-g",
                updated_at=now,
            ),
        ],
        versions={
            "sales_a": [
                ModelVersionSummary(
                    id=ver_a_id,
                    version_num=1,
                    status="published",
                    checksum_sha256="sha-a",
                    created_by="alice",
                    published_at=now,
                    created_at=now,
                )
            ],
            "sales_b": [
                ModelVersionSummary(
                    id=ver_b_id,
                    version_num=1,
                    status="published",
                    checksum_sha256="sha-b",
                    created_by="bob",
                    published_at=now,
                    created_at=now,
                )
            ],
            "shared_a": [
                ModelVersionSummary(
                    id=ver_g_id,
                    version_num=1,
                    status="published",
                    checksum_sha256="sha-g",
                    created_by="root",
                    published_at=now,
                    created_at=now,
                )
            ],
        },
    )

    from semantic_layer.api.admin_router import router as admin_router

    app = FastAPI()
    app.state.settings = cfg
    app.state.datasource_store = ds_store
    app.state.schema_crawler = crawler
    app.state.model_publisher = publisher
    app.include_router(admin_router)
    client = TestClient(app)

    headers_a = _bearer_headers(tenant_id="tenant-a", user_id="alice", roles=("admin",))
    headers_b = _bearer_headers(tenant_id="tenant-b", user_id="bob", roles=("admin",))
    headers_plat = _bearer_headers(tenant_id="ops", user_id="root", roles=("platform_admin",))
    headers_non_admin = _bearer_headers(tenant_id="tenant-a", user_id="u1", roles=("analyst",))

    # Snapshots RBAC & filtering
    assert client.get(f"/api/v1/admin/datasources/{ds_a.id}/snapshots").status_code == 401
    assert (
        client.get(
            f"/api/v1/admin/datasources/{ds_a.id}/snapshots",
            headers=headers_non_admin,
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/admin/datasources/{uuid.uuid4()}/snapshots",
            headers=headers_a,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/admin/datasources/{ds_a.id}/snapshots",
            headers=headers_b,
        ).status_code
        == 403
    )

    snaps_all = client.get(
        f"/api/v1/admin/datasources/{ds_a.id}/snapshots",
        headers=headers_a,
    )
    assert snaps_all.status_code == 200
    assert [s["table_name"] for s in snaps_all.json()] == ["events", "orders"]

    snaps_public = client.get(
        f"/api/v1/admin/datasources/{ds_a.id}/snapshots",
        params={"schema_name": "public"},
        headers=headers_a,
    )
    assert snaps_public.status_code == 200
    assert [s["table_name"] for s in snaps_public.json()] == ["orders"]

    # Models listing scoped by tenant vs platform_admin
    models_a = client.get("/api/v1/admin/models", headers=headers_a)
    assert models_a.status_code == 200
    assert [m["domain"] for m in models_a.json()] == ["sales_a", "shared_a"]

    models_plat = client.get("/api/v1/admin/models", headers=headers_plat)
    assert models_plat.status_code == 200
    assert [m["domain"] for m in models_plat.json()] == ["sales_a", "sales_b", "shared_a"]

    # Versions RBAC & 404
    assert (
        client.get("/api/v1/admin/models/unknown/versions", headers=headers_a).status_code
        == 404
    )
    assert (
        client.get("/api/v1/admin/models/unknown/versions", headers=headers_plat).status_code
        == 404
    )
    assert (
        client.get("/api/v1/admin/models/sales_b/versions", headers=headers_a).status_code
        == 403
    )
    assert (
        client.get("/api/v1/admin/models/shared_a/versions", headers=headers_b).status_code
        == 403
    )

    vers_a = client.get("/api/v1/admin/models/sales_a/versions", headers=headers_a)
    assert vers_a.status_code == 200
    assert vers_a.json()[0]["version_num"] == 1

    vers_shared_a = client.get("/api/v1/admin/models/shared_a/versions", headers=headers_a)
    assert vers_shared_a.status_code == 200

    vers_plat = client.get("/api/v1/admin/models/sales_b/versions", headers=headers_plat)
    assert vers_plat.status_code == 200

    # Publishing assigns caller.tenant_id even for platform_admin and blocks cross-tenant hijacking
    pub_plat = client.post(
        "/api/v1/admin/models/ops_domain/publish",
        headers=headers_plat,
        json={"files": {"domain.yaml": "version: '1.0'\ndomain: ops_domain\ndatasource: pg\n"}},
    )
    assert pub_plat.status_code == 200
    ops_summary = next(d for d in publisher.domains if d.domain == "ops_domain")
    assert ops_summary.tenant_id == "ops"

    hijack_plat = client.post(
        "/api/v1/admin/models/sales_b/publish",
        headers=headers_plat,
        json={"files": {"domain.yaml": "version: '1.0'\ndomain: sales_b\ndatasource: pg_b\n"}},
    )
    assert hijack_plat.status_code == 403
    assert hijack_plat.json()["detail"]["error_code"] == "TENANT_FORBIDDEN"

    mismatch_tenant = client.post(
        "/api/v1/admin/models/ops_domain/publish",
        headers=headers_plat,
        json={
            "files": {"domain.yaml": "version: '1.0'\ndomain: ops_domain\ndatasource: pg\n"},
            "tenant_id": "tenant-a",
        },
    )
    assert mismatch_tenant.status_code == 403
    assert mismatch_tenant.json()["detail"]["error_code"] == "TENANT_FORBIDDEN"


# ---------------------------------------------------------------------------
# 7. CLI: semanticctl dev-token
# ---------------------------------------------------------------------------


def test_semanticctl_dev_token_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    cfg = _settings()

    # Missing secret -> exit code 1
    monkeypatch.delenv("SL_JWT_SECRET", raising=False)
    missing = runner.invoke(cli_app, ["dev-token"])
    assert missing.exit_code == 1

    # Short secret -> exit code 1
    short = runner.invoke(cli_app, ["dev-token", "--secret", "too-short"])
    assert short.exit_code == 1

    # Env var SL_JWT_SECRET + comma-separated roles/org-scopes
    monkeypatch.setenv("SL_JWT_SECRET", _JWT_SECRET)
    ok = runner.invoke(
        cli_app,
        [
            "dev-token",
            "--tenant-id",
            "tenant-z",
            "--user-id",
            "zoe",
            "--roles",
            "admin,power_analyst",
            "--org-scopes",
            "org-1,org-2",
            "--ttl-sec",
            "120",
        ],
    )
    assert ok.exit_code == 0, ok.output
    token = ok.stdout.strip()
    caller: CallerContext = verify_jwt_token(token, cfg)
    assert caller.tenant_id == "tenant-z"
    assert caller.user_id == "zoe"
    assert caller.roles == ("admin", "power_analyst")
    assert caller.org_scopes == ("org-1", "org-2")
    assert caller.allow_unbounded_partition_scan is True
