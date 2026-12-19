from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Self
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidTag

from semantic_layer.auth.context import CallerContext
from semantic_layer.auth.crypto import CredentialCipher, SecretDecryptionError
from semantic_layer.compiler.pipeline import CompiledQuery
from semantic_layer.config import Settings
from semantic_layer.domain.ir import DomainIR, EntityIR
from semantic_layer.domain.yaml_schema import DimensionDef, PhysicalSource
from semantic_layer.execution.drivers import (
    MySqlWarehouseAdapter,
    PostgresWarehouseAdapter,
)
from semantic_layer.execution.executor import (
    QueryExecutor,
    QueryTimeoutError,
    ReadOnlyViolation,
)
from semantic_layer.execution.pool_manager import (
    DatasourcePoolManager,
    test_datasource_connection,
)
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.models import LookupDimensionValuesRequest
from semantic_layer.storage.datasources import (
    DatasourceCreateInput,
    DatasourcePublic,
    DatasourceUpdateInput,
    PostgresDatasourceStore,
)
from semantic_layer.storage.ir_cache import DomainSnapshot

KEY_V1 = b"a" * 32
KEY_V2 = b"b" * 32
KEY_V1_B64 = base64.b64encode(KEY_V1).decode("ascii")
KEY_V2_B64 = base64.b64encode(KEY_V2).decode("ascii")


def _settings(**overrides: object) -> Settings:
    kwargs: dict[str, object] = {
        "meta_db_dsn": "postgresql://user:pass@localhost:5432/meta",
        "master_key": KEY_V1_B64,
    }
    kwargs.update(overrides)
    return Settings(**kwargs)


# ---------------------------------------------------------------------------
# 1. CredentialCipher.from_settings
# ---------------------------------------------------------------------------


def test_cipher_from_settings_supports_keyring_and_aad() -> None:
    cfg = _settings(
        master_key=KEY_V2_B64,
        master_key_id="v2",
        master_keys_json=json.dumps({"v1": KEY_V1_B64}),
    )
    cipher = CredentialCipher.from_settings(cfg)
    assert cipher.active_kid == "v2"

    legacy = CredentialCipher({"v1": KEY_V1}, active_kid="v1")
    old_ct, old_kid = legacy.encrypt("wh-secret", "ds-123")
    assert old_kid == "v1"
    assert cipher.decrypt(old_ct, old_kid, "ds-123") == b"wh-secret"

    new_ct, new_kid = cipher.encrypt("wh-secret-2", "ds-123")
    assert new_kid == "v2"
    assert cipher.decrypt(new_ct, new_kid, "ds-123") == b"wh-secret-2"

    with pytest.raises(InvalidTag):
        cipher.decrypt(new_ct, new_kid, "ds-wrong")

    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(new_ct, "v99", "ds-123")


@pytest.mark.parametrize(
    "bad_json",
    [
        "{not-json",
        "[]",
        json.dumps({"v1": "not-valid-base64!!!"}),
        json.dumps({"v1": base64.b64encode(b"short").decode("ascii")}),
    ],
)
def test_cipher_from_settings_rejects_invalid_master_keys_json(bad_json: str) -> None:
    cfg = _settings(master_keys_json=bad_json)
    with pytest.raises(ValueError):
        CredentialCipher.from_settings(cfg)


# ---------------------------------------------------------------------------
# 2. PostgresDatasourceStore (in-memory fake MetaDB)
# ---------------------------------------------------------------------------


@dataclass
class _FakeMetaCursor:
    db: _FakeMetaDB
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def _row_tuple(self, row: dict[str, Any]) -> tuple[Any, ...]:
        return (
            row["id"],
            row["name"],
            row["tenant_id"],
            row["dialect"],
            row["host"],
            row["port"],
            row["database_name"],
            row["username"],
            row["encrypted_secret"],
            row["secret_kid"],
            row["ssl_mode"],
            row["pool_config"],
            row["max_limit_rows"],
            row["query_timeout_sec"],
            row["created_at"],
            row["updated_at"],
        )

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(sql.split())
        if normalized.startswith("INSERT INTO datasources"):
            (
                ds_id,
                name,
                tenant_id,
                dialect,
                host,
                port,
                database_name,
                username,
                encrypted_secret,
                secret_kid,
                ssl_mode,
                pool_config_json,
                max_limit_rows,
                query_timeout_sec,
            ) = params
            now = datetime.now(UTC)
            record = {
                "id": UUID(str(ds_id)),
                "name": name,
                "tenant_id": tenant_id,
                "dialect": dialect,
                "host": host,
                "port": port,
                "database_name": database_name,
                "username": username,
                "encrypted_secret": encrypted_secret,
                "secret_kid": secret_kid,
                "ssl_mode": ssl_mode,
                "pool_config": (
                    json.loads(pool_config_json)
                    if isinstance(pool_config_json, str)
                    else dict(pool_config_json)
                ),
                "max_limit_rows": max_limit_rows,
                "query_timeout_sec": query_timeout_sec,
                "created_at": now,
                "updated_at": now,
            }
            self.db.rows[record["id"]] = record
            self._rows = [self._row_tuple(record)]
        elif normalized.startswith("DELETE FROM datasources WHERE id = %s"):
            target_id = UUID(str(params[0]))
            existed = self.db.rows.pop(target_id, None) is not None
            self._rows = [(target_id,)] if existed else []
        elif normalized.startswith("SELECT") and "FROM datasources WHERE id = %s" in normalized:
            target_id = UUID(str(params[0]))
            rec = self.db.rows.get(target_id)
            self._rows = [self._row_tuple(rec)] if rec is not None else []
        elif normalized.startswith("SELECT") and "FROM datasources WHERE name = %s" in normalized:
            name = params[0]
            rec = next((r for r in self.db.rows.values() if r["name"] == name), None)
            self._rows = [self._row_tuple(rec)] if rec is not None else []
        elif normalized.startswith("SELECT") and "FROM datasources WHERE tenant_id = %s" in normalized:
            tid = params[0]
            matches = [r for r in self.db.rows.values() if r["tenant_id"] == tid]
            matches.sort(key=lambda r: r["name"])
            self._rows = [self._row_tuple(r) for r in matches]
        elif normalized.startswith("SELECT") and "FROM datasources WHERE secret_kid <> %s" in normalized:
            active_kid = params[0]
            matches = [r for r in self.db.rows.values() if r["secret_kid"] != active_kid]
            self._rows = [self._row_tuple(r) for r in matches]
        elif normalized.startswith("SELECT") and "FROM datasources ORDER BY" in normalized:
            matches = sorted(self.db.rows.values(), key=lambda r: r["name"])
            self._rows = [self._row_tuple(r) for r in matches]
        elif normalized.startswith("UPDATE datasources SET encrypted_secret = %s, secret_kid = %s"):
            encrypted_secret, secret_kid, target_id = params
            rec = self.db.rows[UUID(str(target_id))]
            rec["encrypted_secret"] = encrypted_secret
            rec["secret_kid"] = secret_kid
            rec["updated_at"] = datetime.now(UTC)
            self._rows = []
        elif normalized.startswith("UPDATE datasources SET"):
            target_id = UUID(str(params[-1]))
            rec = self.db.rows.get(target_id)
            if rec is None:
                self._rows = []
                return
            set_clause = normalized.split("SET ", 1)[1].split(" WHERE", 1)[0]
            assignments = [part.strip() for part in set_clause.split(",")]
            param_idx = 0
            for assignment in assignments:
                col = assignment.split("=")[0].strip()
                if col == "updated_at":
                    rec["updated_at"] = datetime.now(UTC)
                else:
                    val = params[param_idx]
                    param_idx += 1
                    if col == "pool_config" and isinstance(val, str):
                        val = json.loads(val)
                    rec[col] = val
            self._rows = [self._row_tuple(rec)]
        elif normalized.startswith("DELETE FROM datasources WHERE id = %s"):
            target_id = UUID(str(params[0]))
            existed = self.db.rows.pop(target_id, None) is not None
            self._rows = [(target_id,)] if existed else []
        else:
            raise AssertionError(f"Unexpected SQL: {normalized}")

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class _FakeMetaConn:
    db: _FakeMetaDB

    def cursor(self) -> _FakeMetaCursor:
        return _FakeMetaCursor(db=self.db)

    @asynccontextmanager
    async def transaction(self):
        yield self


@dataclass
class _FakeMetaPool:
    db: _FakeMetaDB

    @asynccontextmanager
    async def connection(self):
        yield _FakeMetaConn(db=self.db)


@dataclass
class _FakeMetaDB:
    rows: dict[UUID, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.pool = _FakeMetaPool(db=self)


@pytest.mark.asyncio
async def test_datasource_store_crud_redaction_and_key_rotation() -> None:
    db = _FakeMetaDB()
    cipher_v1 = CredentialCipher({"v1": KEY_V1}, active_kid="v1")
    store = PostgresDatasourceStore(db, cipher_v1)

    created = await store.create(
        DatasourceCreateInput(
            name="analytics_pg",
            dialect="postgresql",
            host="pg.internal",
            port=5432,
            database_name="analytics",
            username="ro_user",
            password="super-secret-password",
            pool_config={"max_size": 10},
        ),
        tenant_id="tenant-a",
    )
    assert created.tenant_id == "tenant-a"
    assert created.secret_kid == "v1"
    assert store.decrypt_password(created) == "super-secret-password"
    assert created.config_hash == created.dsn_version

    # Secret must never leak via public model, model_dump, json, or repr
    public = created.to_public()
    assert isinstance(public, DatasourcePublic)
    assert "super-secret-password" not in public.model_dump_json()
    assert "encrypted_secret" not in public.model_dump()
    assert "super-secret-password" not in repr(created)
    assert "encrypted_secret" not in created.model_dump()

    # AAD binding: decrypting with another datasource ID must fail
    with pytest.raises(InvalidTag):
        cipher_v1.decrypt(created.encrypted_secret, created.secret_kid, "other-id")

    # Get by ID / name / list tenant isolation
    by_id = await store.get_by_id(created.id)
    by_name = await store.get_by_name("analytics_pg")
    assert by_id is not None and by_id.id == created.id
    assert by_name is not None and by_name.name == "analytics_pg"

    await store.create(
        DatasourceCreateInput(
            name="tenant_b_mysql",
            dialect="mysql",
            host="mysql.internal",
            port=3306,
            database_name="sales",
            username="ro",
            password="b-secret",
        ),
        tenant_id="tenant-b",
    )
    assert [r.name for r in await store.list(tenant_id="tenant-a")] == ["analytics_pg"]
    assert [r.name for r in await store.list()] == ["analytics_pg", "tenant_b_mysql"]

    # Update password changes config_hash / dsn_version
    updated = await store.update(
        created.id,
        DatasourceUpdateInput(password="rotated-pw", port=5433),
    )
    assert updated is not None
    assert updated.port == 5433
    assert updated.config_hash != created.config_hash
    assert store.decrypt_password(updated) == "rotated-pw"

    # Key rotation re-encrypts v1 rows to v2
    cipher_v2 = CredentialCipher({"v1": KEY_V1, "v2": KEY_V2}, active_kid="v2")
    rotated_store = PostgresDatasourceStore(db, cipher_v2)
    rotated_count = await rotated_store.rotate_keys()
    assert rotated_count == 2
    assert await rotated_store.rotate_keys() == 0

    reloaded = await rotated_store.get_by_id(created.id)
    assert reloaded is not None
    assert reloaded.secret_kid == "v2"
    assert rotated_store.decrypt_password(reloaded) == "rotated-pw"

    # Delete
    assert await rotated_store.delete(created.id) is True
    assert await rotated_store.delete(created.id) is False
    assert await rotated_store.get_by_id(created.id) is None


# ---------------------------------------------------------------------------
# 3. Fake PG / MySQL pools & Warehouse Adapters
# ---------------------------------------------------------------------------


@dataclass
class _FakePgCursor:
    conn: _FakePgConn
    description: list[tuple[str]] | None = None
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.executed.append((sql, tuple(params)))
        norm = " ".join(sql.split())
        if norm == "BEGIN READ ONLY" or norm.startswith("SET LOCAL"):
            self.description = None
            self._rows = []
        elif "pg_backend_pid" in norm:
            self.description = [("backend_id",)]
            self._rows = [(self.conn.info.backend_pid,)]
        elif "FROM pg_roles" in norm:
            self.description = [
                ("rolsuper",),
                ("rolcreaterole",),
                ("rolcreatedb",),
                ("rolreplication",),
                ("rolbypassrls",),
            ]
            self._rows = [
                (
                    self.conn.grants_config.get("rolsuper", False),
                    self.conn.grants_config.get("rolcreaterole", False),
                    self.conn.grants_config.get("rolcreatedb", False),
                    self.conn.grants_config.get("rolreplication", False),
                    self.conn.grants_config.get("rolbypassrls", False),
                )
            ]
        elif "has_table_privilege" in norm:
            self.description = [
                ("has_insert",),
                ("has_update",),
                ("has_delete",),
                ("has_truncate",),
                ("has_select",),
            ]
            self._rows = [
                (
                    self.conn.grants_config.get("has_insert", False),
                    self.conn.grants_config.get("has_update", False),
                    self.conn.grants_config.get("has_delete", False),
                    self.conn.grants_config.get("has_truncate", False),
                    self.conn.grants_config.get("has_select", True),
                )
            ]
        elif "has_schema_privilege" in norm:
            self.description = [("has_create",)]
            self._rows = [(self.conn.grants_config.get("has_create", False),)]
        elif "pg_cancel_backend" in norm:
            self.description = [("pg_cancel_backend",)]
            self._rows = [(True,)]
        elif self.conn.delay_on_select > 0 and norm.startswith("SELECT value"):
            await asyncio.sleep(self.conn.delay_on_select)
            self.description = [("value",)]
            self._rows = [(42,)]
        elif norm.startswith("SELECT 1"):
            self.description = [("?column?",)]
            self._rows = [(1,)]
        else:
            self.description = [("value",)]
            self._rows = [(42,)]

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class _FakePgInfo:
    backend_pid: int = 9001


@dataclass
class _FakePgConn:
    info: _FakePgInfo = field(default_factory=_FakePgInfo)
    grants_config: dict[str, bool] = field(default_factory=dict)
    delay_on_select: float = 0.0
    executed: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    rollback_count: int = 0
    closed: bool = False

    def cursor(self) -> _FakePgCursor:
        return _FakePgCursor(conn=self)

    async def rollback(self) -> None:
        self.rollback_count += 1

    async def close(self) -> None:
        self.closed = True


@dataclass
class _FakePgPool:
    conn: _FakePgConn
    get_count: int = 0
    put_count: int = 0
    opened: bool = False
    closed: bool = False
    in_use: int = 0

    async def open(self, wait: bool = True) -> None:
        self.opened = True

    async def getconn(self, timeout: float | None = None) -> _FakePgConn:
        self.get_count += 1
        self.in_use += 1
        return self.conn

    async def putconn(self, conn: _FakePgConn) -> None:
        self.put_count += 1
        self.in_use = max(0, self.in_use - 1)

    async def close(self) -> None:
        self.closed = True


@dataclass
class _FakeMySqlCursor:
    conn: _FakeMySqlConn
    description: list[tuple[str]] | None = None
    _rows: list[tuple[Any, ...]] = field(default_factory=list)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.conn.executed.append((sql, tuple(params)))
        norm = " ".join(sql.split())
        if norm.startswith("SET "):
            self.description = None
            self._rows = []
        elif norm.startswith("SHOW GRANTS"):
            self.description = [("Grants",)]
            self._rows = [(g,) for g in self.conn.grants]
        elif "CONNECTION_ID()" in norm:
            self.description = [("backend_id",)]
            self._rows = [(self.conn._thread_id,)]
        elif norm.startswith("KILL QUERY"):
            self.description = None
            self._rows = []
        elif norm.startswith("SELECT 1"):
            self.description = [("1",)]
            self._rows = [(1,)]
        else:
            self.description = [("status",)]
            self._rows = [("paid",)]

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


@dataclass
class _FakeMySqlConn:
    _thread_id: int = 777
    grants: list[str] = field(default_factory=lambda: ["GRANT SELECT ON *.* TO 'ro'@'%'"])
    executed: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    rollback_count: int = 0
    closed: bool = False

    def thread_id(self) -> int:
        return self._thread_id

    def cursor(self) -> _FakeMySqlCursor:
        return _FakeMySqlCursor(conn=self)

    async def rollback(self) -> None:
        self.rollback_count += 1

    async def close(self) -> None:
        self.closed = True


@dataclass
class _FakeMySqlPool:
    conn: _FakeMySqlConn
    acquire_count: int = 0
    release_count: int = 0
    closed: bool = False
    wait_closed_called: bool = False

    async def acquire(self) -> _FakeMySqlConn:
        self.acquire_count += 1
        return self.conn

    def release(self, conn: _FakeMySqlConn) -> None:
        self.release_count += 1

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.wait_closed_called = True


@pytest.mark.asyncio
async def test_postgres_adapter_pins_single_conn_cancels_on_control_slot_and_releases() -> None:
    query_conn = _FakePgConn()
    pool = _FakePgPool(conn=query_conn)
    control_conns: list[_FakePgConn] = []

    async def control_connect() -> _FakePgConn:
        c = _FakePgConn(info=_FakePgInfo(backend_pid=9999))
        control_conns.append(c)
        return c

    events: list[str] = []
    adapter = PostgresWarehouseAdapter(
        pool,
        control_connect=control_connect,
        on_acquire=lambda: events.append("acquire"),
        on_release=lambda: events.append("release"),
    )

    assert pool.get_count == 0
    await adapter.begin_read_only()
    assert pool.get_count == 1
    assert await adapter.get_backend_id() == "9001"
    rows = await adapter.execute("SELECT %s AS value", (42,))
    assert rows == [{"value": 42}]
    grants = await adapter.get_grants()
    assert "SELECT" in grants
    # Same connection pinned for all operations
    assert pool.get_count == 1

    # Cancel uses dedicated control connection slot, NOT query pool
    await adapter.cancel("9001")
    assert pool.get_count == 1
    assert len(control_conns) == 1
    assert control_conns[0].closed is True
    assert control_conns[0].executed == [("SELECT pg_cancel_backend(%s)", (9001,))]

    # Release is idempotent, rolls back, returns to pool
    await adapter.release()
    await adapter.release()
    assert query_conn.rollback_count == 1
    assert pool.put_count == 1
    assert events == ["acquire", "release"]


@pytest.mark.asyncio
async def test_mysql_adapter_pins_conn_runs_show_grants_and_control_kill_query() -> None:
    query_conn = _FakeMySqlConn()
    pool = _FakeMySqlPool(conn=query_conn)
    control_conns: list[_FakeMySqlConn] = []

    async def control_connect() -> _FakeMySqlConn:
        c = _FakeMySqlConn(_thread_id=888)
        control_conns.append(c)
        return c

    events: list[str] = []
    adapter = MySqlWarehouseAdapter(
        pool,
        control_connect=control_connect,
        on_acquire=lambda: events.append("acquire"),
        on_release=lambda: events.append("release"),
    )

    assert await adapter.get_backend_id() == "777"
    rows = await adapter.execute("SELECT status FROM orders")
    assert rows == [{"status": "paid"}]
    grants = await adapter.get_grants()
    assert grants == ["GRANT SELECT ON *.* TO 'ro'@'%'"]
    assert pool.acquire_count == 1

    await adapter.cancel("777")
    assert pool.acquire_count == 1
    assert len(control_conns) == 1
    assert control_conns[0].closed is True
    assert control_conns[0].executed == [("KILL QUERY 777", ())]

    await adapter.release()
    await adapter.release()
    assert query_conn.rollback_count == 1
    assert pool.release_count == 1
    assert events == ["acquire", "release"]


@pytest.mark.asyncio
async def test_query_executor_and_enum_lookup_always_release_adapter_on_timeout_and_error() -> None:
    query_conn = _FakePgConn(delay_on_select=0.3)
    pool = _FakePgPool(conn=query_conn)
    control_conns: list[_FakePgConn] = []

    async def control_connect() -> _FakePgConn:
        c = _FakePgConn()
        control_conns.append(c)
        return c

    adapter = PostgresWarehouseAdapter(pool, control_connect=control_connect)
    executor = QueryExecutor(query_timeout_seconds=0.05)
    query = CompiledQuery(
        sql="SELECT value",
        bind_params=[],
        lineage_sql="SELECT value",
        dialect="postgresql",
        datasource="analytics",
        effective_limit=10,
        columns=[],
    )
    # Wait: QueryExecutor waits query_timeout_seconds + 1.0, so override delay > 1.05
    query_conn.delay_on_select = 1.5
    with pytest.raises(QueryTimeoutError):
        await executor.execute(query, adapter, grants=["SELECT"])

    assert pool.put_count == 1
    assert len(control_conns) == 1

    # EnumLookupService releases adapter even if rate limiter raises before execute()
    class _FailingRateLimiter:
        async def consume(self, key: str) -> None:
            raise RuntimeError("rate limiter boom")

    mysql_conn = _FakeMySqlConn()
    mysql_pool = _FakeMySqlPool(conn=mysql_conn)

    class _Resolver:
        async def resolve_adapter(self, datasource: str):
            # Force pin immediately so we can observe release on early error
            ad = MySqlWarehouseAdapter(mysql_pool, control_connect=control_connect)
            await ad.get_backend_id()
            return ad, "mysql", ["SELECT"]

    class _FakeIRCache:
        def snapshots(self) -> dict[str, DomainSnapshot]:
            entity = EntityIR(
                name="orders",
                domain="sales",
                primary_key="order_id",
                physical_source=PhysicalSource(table="sales.orders"),
                dimensions={
                    "status": DimensionDef(
                        name="status",
                        column="status",
                        type="string",
                        allow_live_lookup=True,
                    )
                },
            )
            ir = DomainIR(
                version="1.0",
                domain="sales",
                datasource="sales_mysql",
                entities={"orders": entity},
            )
            return {
                "sales": DomainSnapshot(
                    domain="sales",
                    version_id="v1",
                    compiled_ir=ir.to_dict(),
                    tenant_id="t1",
                )
            }

    enum_svc = EnumLookupService(
        ir_cache=_FakeIRCache(),  # type: ignore[arg-type]
        rate_limiter=_FailingRateLimiter(),  # type: ignore[arg-type]
        adapter_resolver=_Resolver(),
    )
    caller = CallerContext(
        tenant_id="t1",
        user_id="u1",
        roles=("analyst",),
        trace_id="tr-1",
    )
    with pytest.raises(RuntimeError, match="rate limiter boom"):
        await enum_svc.lookup(
            LookupDimensionValuesRequest(
                domain="sales",
                entity="orders",
                dimension="status",
                keyword="pa",
                limit=5,
            ),
            caller,
        )
    assert mysql_pool.release_count == 1


# ---------------------------------------------------------------------------
# 4. DatasourcePoolManager & test_datasource_connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pool_manager_lazy_pooling_gauge_drain_and_close_all() -> None:
    meta_db = _FakeMetaDB()
    cipher = CredentialCipher({"v1": KEY_V1}, active_kid="v1")
    store = PostgresDatasourceStore(meta_db, cipher)
    record = await store.create(
        DatasourceCreateInput(
            name="warehouse_pg",
            dialect="postgresql",
            host="pg.internal",
            port=5432,
            database_name="wh",
            username="ro",
            password="pw1",
        )
    )

    created_pg_pools: list[_FakePgPool] = []

    def pg_factory(conninfo: str, *, min_size: int, max_size: int, timeout: float) -> _FakePgPool:
        assert min_size == 1
        assert max_size == 15
        assert "pw1" in conninfo or "pw2" in conninfo
        p = _FakePgPool(conn=_FakePgConn())
        created_pg_pools.append(p)
        return p

    gauge_updates: list[tuple[str, int]] = []
    manager = DatasourcePoolManager(
        store,
        min_size=1,
        max_size=15,
        acquire_timeout_sec=3.0,
        drain_timeout_sec=1.0,
        pg_pool_factory=pg_factory,
        on_in_use_change=lambda ds, count: gauge_updates.append((ds, count)),
    )
    assert isinstance(manager, WarehouseAdapterResolver)

    # First resolve lazily creates pool, reuses it on second resolve
    ad1, dialect1, _ = await manager.resolve_adapter("warehouse_pg")
    ad2, dialect2, _ = await manager.resolve_adapter("warehouse_pg")
    assert dialect1 == "postgresql" and dialect2 == "postgresql"
    assert len(created_pg_pools) == 1
    assert created_pg_pools[0].opened is True

    # Pin ad1 so old pool has 1 active lease
    await ad1.execute("SELECT 1")
    assert manager.in_use_count("warehouse_pg") == 1
    assert gauge_updates[-1] == ("warehouse_pg", 1)

    # Update password -> config_hash changes -> next resolve swaps pool & drains old pool
    await store.update(record.id, DatasourceUpdateInput(password="pw2"))
    ad3, _, _ = await manager.resolve_adapter("warehouse_pg")
    assert len(created_pg_pools) == 2
    old_pool, new_pool = created_pg_pools
    assert old_pool.closed is False  # Still draining because ad1 is active

    await ad3.execute("SELECT 1")
    assert manager.in_use_count("warehouse_pg") == 2

    # Release ad1 -> old pool finishes draining and closes automatically
    await ad1.release()
    await asyncio.sleep(0.05)
    assert old_pool.closed is True
    assert manager.in_use_count("warehouse_pg") == 1

    await ad3.release()
    await ad2.release()
    assert manager.in_use_count("warehouse_pg") == 0

    # Explicit invalidate + close_all
    await manager.invalidate("warehouse_pg")
    await asyncio.sleep(0.05)
    assert new_pool.closed is True

    # Resolve again and verify close_all closes remaining pools
    ad4, _, _ = await manager.resolve_adapter("warehouse_pg")
    await ad4.release()
    assert len(created_pg_pools) == 3
    await manager.close_all()
    assert created_pg_pools[2].closed is True


@pytest.mark.asyncio
async def test_test_datasource_connection_validates_and_rejects_mutating_grants() -> None:
    meta_db = _FakeMetaDB()
    cipher = CredentialCipher({"v1": KEY_V1}, active_kid="v1")
    store = PostgresDatasourceStore(meta_db, cipher)
    record = await store.create(
        DatasourceCreateInput(
            name="readonly_pg",
            dialect="postgresql",
            host="pg.internal",
            port=5432,
            database_name="wh",
            username="ro",
            password="pw",
        )
    )

    ro_pool = _FakePgPool(conn=_FakePgConn(grants_config={"has_select": True}))
    rw_pool = _FakePgPool(
        conn=_FakePgConn(grants_config={"has_select": True, "has_insert": True})
    )

    ro_mgr = DatasourcePoolManager(
        store,
        pg_pool_factory=lambda *a, **kw: ro_pool,
    )
    ok_res = await test_datasource_connection(record, pool_manager=ro_mgr)
    assert ok_res.ok is True
    assert ok_res.read_only is True
    assert ok_res.latency_ms >= 0
    assert "SELECT" in ok_res.grants
    assert ro_pool.put_count == 1

    rw_mgr = DatasourcePoolManager(
        store,
        pg_pool_factory=lambda *a, **kw: rw_pool,
    )
    with pytest.raises(ReadOnlyViolation):
        await test_datasource_connection(record, pool_manager=rw_mgr)
    # Connection must still be returned to pool even on ReadOnlyViolation
    assert rw_pool.put_count == 1


@pytest.mark.asyncio
async def test_doris_pool_manager_lifecycle_and_pg_role_grant_flags() -> None:
    meta_db = _FakeMetaDB()
    cipher = CredentialCipher({"v1": KEY_V1}, active_kid="v1")
    store = PostgresDatasourceStore(meta_db, cipher)
    await store.create(
        DatasourceCreateInput(
            name="doris_dw",
            dialect="doris",
            host="doris.internal",
            port=9030,
            database_name="mart",
            username="ro",
            password="doris-secret",
        )
    )

    doris_pool = _FakeMySqlPool(conn=_FakeMySqlConn(_thread_id=505))
    manager = DatasourcePoolManager(
        store,
        mysql_pool_factory=lambda **kw: doris_pool,
    )
    adapter, dialect, grants = await manager.resolve_adapter("doris_dw")
    assert dialect == "doris"
    assert grants is None
    assert isinstance(adapter, MySqlWarehouseAdapter)
    assert await adapter.get_backend_id() == "505"
    await adapter.release()
    await manager.close_all()
    assert doris_pool.closed is True
    assert doris_pool.wait_closed_called is True

    # Postgres role flags & schema CREATE trigger strict_readonly_check
    role_pool = _FakePgPool(
        conn=_FakePgConn(grants_config={"has_select": True, "rolbypassrls": True, "has_create": True})
    )
    role_adapter = PostgresWarehouseAdapter(role_pool)
    pg_grants = await role_adapter.get_grants()
    assert {"BYPASSRLS", "CREATE", "SELECT"}.issubset(set(pg_grants))
    await role_adapter.release()
    assert role_pool.put_count == 1


@pytest.mark.asyncio
async def test_pg_adapter_omits_empty_params_and_parameterizes_pg_toast_like() -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _StrictCursor:
        def __init__(self) -> None:
            self.description = [("v",)]

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def execute(self, *args: Any, **kwargs: Any) -> None:
            calls.append((args, kwargs))

        async def fetchall(self) -> list[tuple[Any, ...]]:
            return [(1,)]

    class _StrictConn:
        closed = False

        def cursor(self) -> _StrictCursor:
            return _StrictCursor()

        async def rollback(self) -> None:
            return None

    adapter = PostgresWarehouseAdapter(_FakePgPool(conn=_StrictConn()))
    await adapter.execute("SELECT '%' AS pct")
    assert calls[-1] == (("SELECT '%' AS pct",), {})

    await adapter.get_grants()
    schema_call = calls[-1][0]
    assert len(schema_call) == 2
    assert "pg_toast%" not in schema_call[0]
    assert schema_call[1] == ("pg_toast%",)
    await adapter.release()

