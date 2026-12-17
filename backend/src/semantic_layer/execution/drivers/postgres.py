from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import psycopg

from semantic_layer.execution.drivers._common import maybe_await, rows_to_dicts

ControlConnectFn = Callable[[], Awaitable[Any]]


class PostgresWarehouseAdapter:
    """Per-query PostgreSQL adapter pinning a single pooled connection until release()."""

    def __init__(
        self,
        pool: Any,
        *,
        conninfo: str | None = None,
        control_connect: ControlConnectFn | None = None,
        acquire_timeout_sec: float = 3.0,
        control_timeout_sec: float = 2.0,
        on_acquire: Callable[[], None] | None = None,
        on_release: Callable[[], None] | None = None,
    ) -> None:
        self._pool = pool
        self._conninfo = conninfo
        self._control_connect = control_connect
        self._acquire_timeout_sec = acquire_timeout_sec
        self._control_timeout_sec = control_timeout_sec
        self._on_acquire = on_acquire
        self._on_release = on_release
        self._conn: Any | None = None
        self._released = False

    @property
    def conn(self) -> Any | None:
        """Expose the pinned connection for backend PID inspection."""
        return self._conn

    async def _ensure_conn(self) -> Any:
        if self._released:
            raise RuntimeError("PostgresWarehouseAdapter has already been released")
        if self._conn is not None:
            return self._conn

        sig = inspect.signature(self._pool.getconn)
        if "timeout" in sig.parameters:
            conn = await self._pool.getconn(timeout=self._acquire_timeout_sec)
        else:
            conn = await asyncio.wait_for(
                self._pool.getconn(), timeout=self._acquire_timeout_sec
            )
        self._conn = conn
        if self._on_acquire is not None:
            self._on_acquire()
        return conn

    async def begin_read_only(self) -> None:
        """Start an explicit read-only transaction on the pinned connection."""
        conn = await self._ensure_conn()
        async with conn.cursor() as cur:
            await cur.execute("BEGIN READ ONLY")

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Execute SQL on the pinned connection and return mapping rows."""
        conn = await self._ensure_conn()
        bound = tuple(params)
        async with conn.cursor() as cur:
            if bound:
                await cur.execute(sql, bound)
            else:
                await cur.execute(sql)
            if cur.description is None:
                return []
            rows = await cur.fetchall()
            return rows_to_dicts(cur.description, rows)

    async def get_backend_id(self) -> str:
        """Return the PostgreSQL backend PID for the pinned session."""
        conn = await self._ensure_conn()
        info = getattr(conn, "info", None)
        backend_pid = getattr(info, "backend_pid", None)
        if backend_pid is not None:
            return str(backend_pid)
        rows = await self.execute("SELECT pg_backend_pid() AS backend_id")
        if not rows:
            raise RuntimeError("Failed to determine PostgreSQL backend PID")
        return str(next(iter(rows[0].values())))

    async def get_grants(self) -> list[str]:
        """Inspect pg_roles flags and table/schema privileges for strict_readonly_check."""
        grants: list[str] = []

        role_rows = await self.execute(
            """
            SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
            FROM pg_roles
            WHERE rolname = current_user
            """
        )
        if role_rows:
            role = role_rows[0]
            flag_map = {
                "SUPER": role.get("rolsuper"),
                "CREATEROLE": role.get("rolcreaterole"),
                "CREATEDB": role.get("rolcreatedb"),
                "REPLICATION": role.get("rolreplication"),
                "BYPASSRLS": role.get("rolbypassrls"),
            }
            grants.extend(name for name, enabled in flag_map.items() if bool(enabled))

        table_rows = await self.execute(
            """
            SELECT
                bool_or(has_table_privilege(current_user, c.oid, 'INSERT')) AS has_insert,
                bool_or(has_table_privilege(current_user, c.oid, 'UPDATE')) AS has_update,
                bool_or(has_table_privilege(current_user, c.oid, 'DELETE')) AS has_delete,
                bool_or(has_table_privilege(current_user, c.oid, 'TRUNCATE')) AS has_truncate,
                bool_or(has_table_privilege(current_user, c.oid, 'SELECT')) AS has_select
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
            """
        )
        if table_rows:
            privs = table_rows[0]
            for key, label in (
                ("has_insert", "INSERT"),
                ("has_update", "UPDATE"),
                ("has_delete", "DELETE"),
                ("has_truncate", "TRUNCATE"),
                ("has_select", "SELECT"),
            ):
                if bool(privs.get(key)):
                    grants.append(label)

        schema_rows = await self.execute(
            """
            SELECT bool_or(has_schema_privilege(current_user, n.oid, 'CREATE')) AS has_create
            FROM pg_namespace n
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE %s
            """,
            ("pg_toast%",),
        )
        if schema_rows and bool(schema_rows[0].get("has_create")):
            grants.append("CREATE")

        return grants

    async def _open_control_conn(self) -> Any:
        if self._control_connect is not None:
            return await self._control_connect()
        if self._conninfo is not None:
            timeout_sec = max(1, int(self._control_timeout_sec))
            return await psycopg.AsyncConnection.connect(
                self._conninfo,
                autocommit=True,
                connect_timeout=timeout_sec,
            )
        raise RuntimeError("Control connection is not configured for PostgreSQL cancellation")

    async def cancel(self, backend_id: str) -> None:
        """Cancel a running query using a dedicated control connection outside the pool."""
        if not str(backend_id).isdigit():
            raise ValueError(f"Invalid PostgreSQL backend PID: {backend_id!r}")
        pid = int(backend_id)

        async def _do_cancel() -> None:
            control_conn = await self._open_control_conn()
            try:
                async with control_conn.cursor() as cur:
                    await cur.execute("SELECT pg_cancel_backend(%s)", (pid,))
            finally:
                with contextlib.suppress(Exception):
                    await maybe_await(control_conn.close())

        await asyncio.wait_for(_do_cancel(), timeout=self._control_timeout_sec)

    async def release(self) -> None:
        """Roll back any open read-only transaction and return the connection to the pool."""
        if self._released:
            return
        self._released = True
        conn = self._conn
        self._conn = None
        if conn is None:
            return

        try:
            if hasattr(conn, "rollback") and not getattr(conn, "closed", False):
                with contextlib.suppress(Exception):
                    await maybe_await(conn.rollback())
            await maybe_await(self._pool.putconn(conn))
        finally:
            if self._on_release is not None:
                self._on_release()
