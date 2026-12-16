from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import asyncmy

from semantic_layer.execution.drivers._common import maybe_await, rows_to_dicts

ControlConnectFn = Callable[[], Awaitable[Any]]


class MySqlWarehouseAdapter:
    """Per-query MySQL/Doris adapter pinning a single pooled connection until release()."""

    def __init__(
        self,
        pool: Any,
        *,
        connect_kwargs: Mapping[str, Any] | None = None,
        control_connect: ControlConnectFn | None = None,
        acquire_timeout_sec: float = 3.0,
        control_timeout_sec: float = 2.0,
        on_acquire: Callable[[], None] | None = None,
        on_release: Callable[[], None] | None = None,
    ) -> None:
        self._pool = pool
        self._connect_kwargs = dict(connect_kwargs) if connect_kwargs is not None else None
        self._control_connect = control_connect
        self._acquire_timeout_sec = acquire_timeout_sec
        self._control_timeout_sec = control_timeout_sec
        self._on_acquire = on_acquire
        self._on_release = on_release
        self._conn: Any | None = None
        self._released = False

    @property
    def conn(self) -> Any | None:
        """Expose the pinned connection for thread ID inspection."""
        return self._conn

    async def _ensure_conn(self) -> Any:
        if self._released:
            raise RuntimeError("MySqlWarehouseAdapter has already been released")
        if self._conn is not None:
            return self._conn

        conn = await asyncio.wait_for(
            self._pool.acquire(), timeout=self._acquire_timeout_sec
        )
        self._conn = conn
        if self._on_acquire is not None:
            self._on_acquire()
        return conn

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Execute SQL on the pinned connection and return mapping rows."""
        conn = await self._ensure_conn()
        bound = tuple(params)
        async with conn.cursor() as cur:
            await cur.execute(sql, bound)
            if cur.description is None:
                return []
            rows = await cur.fetchall()
            return rows_to_dicts(cur.description, rows)

    async def get_backend_id(self) -> str:
        """Return the MySQL/Doris connection thread ID."""
        conn = await self._ensure_conn()
        thread_id_fn = getattr(conn, "thread_id", None)
        if callable(thread_id_fn):
            value = await maybe_await(thread_id_fn())
            if value is not None:
                return str(value)
        rows = await self.execute("SELECT CONNECTION_ID() AS backend_id")
        if not rows:
            raise RuntimeError("Failed to determine MySQL/Doris connection ID")
        return str(next(iter(rows[0].values())))

    async def get_grants(self) -> list[str]:
        """Run SHOW GRANTS FOR CURRENT_USER() and return normalized grant strings."""
        rows = await self.execute("SHOW GRANTS FOR CURRENT_USER()")
        return [str(value) for row in rows for value in row.values()]

    async def _open_control_conn(self) -> Any:
        if self._control_connect is not None:
            return await self._control_connect()
        if self._connect_kwargs is not None:
            kwargs = dict(self._connect_kwargs)
            kwargs.setdefault("connect_timeout", max(1, int(self._control_timeout_sec)))
            kwargs["autocommit"] = True
            return await asyncmy.connect(**kwargs)
        raise RuntimeError("Control connection is not configured for MySQL/Doris cancellation")

    async def cancel(self, backend_id: str) -> None:
        """Cancel a running query using a dedicated control connection outside the pool."""
        if not str(backend_id).isdigit():
            raise ValueError(f"Invalid MySQL/Doris connection ID: {backend_id!r}")
        pid = int(backend_id)

        async def _do_cancel() -> None:
            control_conn = await self._open_control_conn()
            try:
                async with control_conn.cursor() as cur:
                    await cur.execute(f"KILL QUERY {pid}")
            finally:
                with contextlib.suppress(Exception):
                    await maybe_await(control_conn.close())

        await asyncio.wait_for(_do_cancel(), timeout=self._control_timeout_sec)

    async def release(self) -> None:
        """Reset any transaction state and return the connection to the pool."""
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
            await maybe_await(self._pool.release(conn))
        finally:
            if self._on_release is not None:
                self._on_release()
