from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID

import asyncmy
import psycopg.conninfo
from psycopg_pool import AsyncConnectionPool

from semantic_layer.compiler.dialect import DialectName
from semantic_layer.execution.drivers._common import maybe_await
from semantic_layer.execution.drivers.mysql import MySqlWarehouseAdapter
from semantic_layer.execution.drivers.postgres import PostgresWarehouseAdapter
from semantic_layer.execution.executor import (
    AsyncSQLAdapter,
    ReadOnlyViolation,
    strict_readonly_check,
)
from semantic_layer.retrieval.enum_lookup import WarehouseAdapterResolver
from semantic_layer.storage.datasources import DatasourceRecord


class DatasourceNotFoundError(LookupError):
    """Raised when a referenced warehouse datasource does not exist."""


class DatasourceStoreProtocol(Protocol):
    """Minimal store interface consumed by DatasourcePoolManager."""

    async def get_by_name(self, name: str) -> DatasourceRecord | None: ...

    def decrypt_password(self, record: DatasourceRecord) -> str: ...


PgPoolFactory = Callable[..., Any]
MySqlPoolFactory = Callable[..., Any]
ControlConnectFactory = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class ConnectionTestResult:
    """Result returned by test_datasource_connection()."""

    ok: bool
    latency_ms: float
    read_only: bool
    grants: list[str]
    error: str | None = None


@dataclass(slots=True, eq=False)
class _PoolEntry:
    datasource_id: UUID
    datasource_name: str
    dialect: DialectName
    config_hash: str
    pool: Any
    conninfo: str | None = None
    connect_kwargs: dict[str, Any] | None = None
    active_leases: int = 0
    drained_event: asyncio.Event = field(default_factory=asyncio.Event)
    superseded: bool = False
    closed: bool = False

    def __post_init__(self) -> None:
        if self.active_leases == 0:
            self.drained_event.set()


async def _close_pool(pool: Any) -> None:
    """Close either a psycopg_pool.AsyncConnectionPool or an asyncmy.Pool."""
    if hasattr(pool, "close"):
        await maybe_await(pool.close())
    if hasattr(pool, "wait_closed"):
        await maybe_await(pool.wait_closed())


def _default_pg_pool_factory(
    conninfo: str,
    *,
    min_size: int,
    max_size: int,
    timeout: float,
) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        conninfo=conninfo,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        open=False,
    )


async def _default_mysql_pool_factory(
    *,
    host: str,
    port: int,
    db: str,
    user: str,
    password: str,
    minsize: int,
    maxsize: int,
    connect_timeout: int,
) -> Any:
    return await asyncmy.create_pool(
        host=host,
        port=port,
        db=db,
        user=user,
        password=password,
        minsize=minsize,
        maxsize=maxsize,
        connect_timeout=connect_timeout,
    )


class DatasourcePoolManager(WarehouseAdapterResolver):
    """Lazily manages isolated per-datasource async pools and graceful config-change draining."""

    def __init__(
        self,
        store: DatasourceStoreProtocol,
        *,
        min_size: int = 1,
        max_size: int = 20,
        acquire_timeout_sec: float = 3.0,
        drain_timeout_sec: float = 10.0,
        control_timeout_sec: float = 2.0,
        strict_readonly: bool = True,
        pg_pool_factory: PgPoolFactory | None = None,
        mysql_pool_factory: MySqlPoolFactory | None = None,
        pg_control_connect: ControlConnectFactory | None = None,
        mysql_control_connect: ControlConnectFactory | None = None,
        on_in_use_change: Callable[[str, int], None] | None = None,
    ) -> None:
        if min_size < 0:
            raise ValueError("min_size must be >= 0")
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        if acquire_timeout_sec <= 0:
            raise ValueError("acquire_timeout_sec must be > 0")
        if drain_timeout_sec < 0:
            raise ValueError("drain_timeout_sec must be >= 0")

        self._store = store
        self._min_size = min_size
        self._max_size = max_size
        self._acquire_timeout_sec = acquire_timeout_sec
        self._drain_timeout_sec = drain_timeout_sec
        self._control_timeout_sec = control_timeout_sec
        self._strict_readonly = strict_readonly
        self._pg_pool_factory = pg_pool_factory or _default_pg_pool_factory
        self._mysql_pool_factory = mysql_pool_factory or _default_mysql_pool_factory
        self._pg_control_connect = pg_control_connect
        self._mysql_control_connect = mysql_control_connect
        self._on_in_use_change = on_in_use_change

        self._pools: dict[str, _PoolEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._draining_entries: set[_PoolEntry] = set()
        self._drain_tasks: set[asyncio.Task[None]] = set()

    @property
    def strict_readonly(self) -> bool:
        return self._strict_readonly

    @strict_readonly.setter
    def strict_readonly(self, value: bool) -> None:
        self._strict_readonly = bool(value)

    def _lock_for(self, datasource: str) -> asyncio.Lock:
        lock = self._locks.get(datasource)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[datasource] = lock
        return lock

    def in_use_count(self, datasource: str) -> int:
        """Return total active connection leases across current and draining pools."""
        total = 0
        active = self._pools.get(datasource)
        if active is not None:
            total += active.active_leases
        for entry in self._draining_entries:
            if entry.datasource_name == datasource:
                total += entry.active_leases
        return total

    def _notify_in_use(self, datasource: str) -> None:
        if self._on_in_use_change is not None:
            self._on_in_use_change(datasource, self.in_use_count(datasource))

    def _make_lease_hooks(
        self, entry: _PoolEntry
    ) -> tuple[Callable[[], None], Callable[[], None]]:
        def _on_acquire() -> None:
            entry.active_leases += 1
            entry.drained_event.clear()
            self._notify_in_use(entry.datasource_name)

        def _on_release() -> None:
            entry.active_leases = max(0, entry.active_leases - 1)
            if entry.active_leases == 0:
                entry.drained_event.set()
            self._notify_in_use(entry.datasource_name)

        return _on_acquire, _on_release

    def _pool_bounds(self, record: DatasourceRecord) -> tuple[int, int]:
        max_size = max(1, int(record.pool_config.get("max_size", self._max_size)))
        min_size = max(0, min(int(record.pool_config.get("min_size", self._min_size)), max_size))
        return min_size, max_size

    async def _build_entry(
        self,
        record: DatasourceRecord,
        *,
        password: str | None = None,
        min_size_override: int | None = None,
        max_size_override: int | None = None,
    ) -> _PoolEntry:
        secret = password if password is not None else self._store.decrypt_password(record)
        min_size, max_size = self._pool_bounds(record)
        if min_size_override is not None:
            min_size = min_size_override
        if max_size_override is not None:
            max_size = max_size_override

        if record.dialect == "postgresql":
            conninfo = psycopg.conninfo.make_conninfo(
                host=record.host,
                port=record.port,
                dbname=record.database_name,
                user=record.username,
                password=secret,
                sslmode=record.ssl_mode,
            )
            pool = await maybe_await(
                self._pg_pool_factory(
                    conninfo,
                    min_size=min_size,
                    max_size=max_size,
                    timeout=self._acquire_timeout_sec,
                )
            )
            if hasattr(pool, "open"):
                await maybe_await(pool.open(wait=True))
            return _PoolEntry(
                datasource_id=record.id,
                datasource_name=record.name,
                dialect=record.dialect,
                config_hash=record.config_hash,
                pool=pool,
                conninfo=conninfo,
            )

        connect_kwargs: dict[str, Any] = {
            "host": record.host,
            "port": record.port,
            "db": record.database_name,
            "user": record.username,
            "password": secret,
        }
        pool = await maybe_await(
            self._mysql_pool_factory(
                **connect_kwargs,
                minsize=min_size,
                maxsize=max_size,
                connect_timeout=max(1, int(self._acquire_timeout_sec)),
            )
        )
        return _PoolEntry(
            datasource_id=record.id,
            datasource_name=record.name,
            dialect=record.dialect,
            config_hash=record.config_hash,
            pool=pool,
            connect_kwargs=connect_kwargs,
        )

    def _build_adapter(self, entry: _PoolEntry) -> AsyncSQLAdapter:
        on_acquire, on_release = self._make_lease_hooks(entry)
        if entry.dialect == "postgresql":
            control_connect = (
                (lambda: self._pg_control_connect(entry.conninfo))
                if self._pg_control_connect is not None
                else None
            )
            return PostgresWarehouseAdapter(
                entry.pool,
                conninfo=entry.conninfo,
                control_connect=control_connect,
                acquire_timeout_sec=self._acquire_timeout_sec,
                control_timeout_sec=self._control_timeout_sec,
                on_acquire=on_acquire,
                on_release=on_release,
            )

        control_connect = (
            (lambda: self._mysql_control_connect(entry.connect_kwargs))
            if self._mysql_control_connect is not None
            else None
        )
        return MySqlWarehouseAdapter(
            entry.pool,
            connect_kwargs=entry.connect_kwargs,
            control_connect=control_connect,
            acquire_timeout_sec=self._acquire_timeout_sec,
            control_timeout_sec=self._control_timeout_sec,
            on_acquire=on_acquire,
            on_release=on_release,
        )

    async def _drain_and_close(self, entry: _PoolEntry) -> None:
        try:
            if entry.active_leases > 0 and self._drain_timeout_sec > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        entry.drained_event.wait(),
                        timeout=self._drain_timeout_sec,
                    )
            if not entry.closed:
                entry.closed = True
                await _close_pool(entry.pool)
        finally:
            self._draining_entries.discard(entry)
            self._notify_in_use(entry.datasource_name)

    def _schedule_drain(self, entry: _PoolEntry) -> None:
        entry.superseded = True
        self._draining_entries.add(entry)
        task = asyncio.create_task(
            self._drain_and_close(entry),
            name=f"drain-pool-{entry.datasource_name}",
        )
        self._drain_tasks.add(task)
        task.add_done_callback(self._drain_tasks.discard)

    async def resolve_adapter(
        self, datasource: str
    ) -> tuple[AsyncSQLAdapter, DialectName, Iterable[str] | None]:
        """Resolve a datasource name into a leased adapter, dialect, and deferred grant check."""
        record = await self._store.get_by_name(datasource)
        if record is None:
            raise DatasourceNotFoundError(f"Unknown datasource: {datasource!r}")

        async with self._lock_for(datasource):
            entry = self._pools.get(datasource)
            if (
                entry is None
                or entry.datasource_id != record.id
                or entry.config_hash != record.config_hash
            ):
                new_entry = await self._build_entry(record)
                old_entry = self._pools.get(datasource)
                self._pools[datasource] = new_entry
                if old_entry is not None:
                    self._schedule_drain(old_entry)
                entry = new_entry

        return self._build_adapter(entry), entry.dialect, None

    async def build_ephemeral_adapter(
        self,
        record: DatasourceRecord,
        *,
        password: str | None = None,
    ) -> tuple[AsyncSQLAdapter, Callable[[], Awaitable[None]]]:
        """Create a single-use pooled adapter and cleanup callback for connection probing."""
        entry = await self._build_entry(
            record,
            password=password,
            min_size_override=1,
            max_size_override=1,
        )
        adapter = self._build_adapter(entry)

        async def _cleanup() -> None:
            release = getattr(adapter, "release", None)
            if release is not None:
                await release()
            if not entry.closed:
                entry.closed = True
                await _close_pool(entry.pool)

        return adapter, _cleanup

    async def invalidate(self, datasource_name: str) -> None:
        """Swap out any cached pool for datasource_name and drain it gracefully."""
        async with self._lock_for(datasource_name):
            entry = self._pools.pop(datasource_name, None)
            if entry is not None:
                self._schedule_drain(entry)

    async def close_all(self) -> None:
        """Close all active and draining warehouse pools cleanly on shutdown."""
        active_entries = list(self._pools.values())
        self._pools.clear()
        for entry in active_entries:
            self._schedule_drain(entry)

        pending = list(self._drain_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        for entry in list(self._draining_entries):
            if not entry.closed:
                entry.closed = True
                with contextlib.suppress(Exception):
                    await _close_pool(entry.pool)
            self._draining_entries.discard(entry)


async def test_datasource_connection(
    datasource: DatasourceRecord | str,
    *,
    pool_manager: DatasourcePoolManager | None = None,
    store: DatasourceStoreProtocol | None = None,
    password: str | None = None,
    timeout_sec: float = 5.0,
    strict_readonly: bool | None = None,
    adapter: AsyncSQLAdapter | None = None,
) -> ConnectionTestResult:
    """Run a <=5s SELECT 1 connectivity probe and read-only privilege validation."""
    if timeout_sec <= 0:
        raise ValueError("timeout_sec must be > 0")
    effective_timeout = min(float(timeout_sec), 5.0)
    use_strict_readonly = (
        strict_readonly
        if strict_readonly is not None
        else (pool_manager.strict_readonly if pool_manager is not None else True)
    )

    cleanup: Callable[[], Awaitable[None]] | None = None
    leased_adapter: AsyncSQLAdapter | None = adapter

    if leased_adapter is None:
        if isinstance(datasource, str):
            if pool_manager is None:
                raise ValueError("pool_manager is required when datasource is passed by name")
            leased_adapter, _, _ = await pool_manager.resolve_adapter(datasource)
        elif pool_manager is not None and password is None:
            existing = await pool_manager._store.get_by_name(datasource.name)
            if existing is not None and existing.config_hash == datasource.config_hash:
                leased_adapter, _, _ = await pool_manager.resolve_adapter(datasource.name)
            else:
                leased_adapter, cleanup = await pool_manager.build_ephemeral_adapter(
                    datasource, password=password
                )
        elif pool_manager is not None:
            leased_adapter, cleanup = await pool_manager.build_ephemeral_adapter(
                datasource, password=password
            )
        else:
            if store is None and password is None:
                raise ValueError(
                    "Provide adapter, pool_manager, store, or password to test connection"
                )
            temp_store = store or _InlinePasswordStore(datasource, password or "")
            temp_manager = DatasourcePoolManager(
                temp_store,
                min_size=1,
                max_size=1,
                acquire_timeout_sec=effective_timeout,
            )
            leased_adapter, cleanup = await temp_manager.build_ephemeral_adapter(
                datasource, password=password
            )

    assert leased_adapter is not None

    async def _probe() -> tuple[list[str], float]:
        start = time.perf_counter()
        await leased_adapter.execute("SELECT 1")
        grants: list[str] = []
        if use_strict_readonly:
            grant_getter = getattr(leased_adapter, "get_grants", None)
            if grant_getter is None:
                raise ReadOnlyViolation(
                    "Strict read-only validation requires adapter.get_grants()"
                )
            grants = [str(g) for g in await grant_getter()]
            strict_readonly_check(grants)
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        return grants, elapsed_ms

    try:
        grants, latency_ms = await asyncio.wait_for(_probe(), timeout=effective_timeout)
        return ConnectionTestResult(
            ok=True,
            latency_ms=latency_ms,
            read_only=use_strict_readonly,
            grants=grants,
        )
    finally:
        if cleanup is not None:
            await cleanup()
        else:
            release = getattr(leased_adapter, "release", None)
            if release is not None:
                await release()


class _InlinePasswordStore:
    def __init__(self, record: DatasourceRecord, password: str) -> None:
        self._record = record
        self._password = password

    async def get_by_name(self, name: str) -> DatasourceRecord | None:
        return self._record if name == self._record.name else None

    def decrypt_password(self, record: DatasourceRecord) -> str:
        return self._password


test_datasource_connection.__test__ = False  # type: ignore[attr-defined]


__all__ = [
    "ConnectionTestResult",
    "DatasourceNotFoundError",
    "DatasourcePoolManager",
    "test_datasource_connection",
]
