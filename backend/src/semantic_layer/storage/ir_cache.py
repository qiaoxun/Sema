import asyncio
import contextlib
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg
import psycopg.sql
import structlog

from semantic_layer.storage.db import MetadataDB

logger = structlog.get_logger(__name__)


def _safe_error_context(exc: BaseException) -> dict[str, str]:
    """Return diagnostic fields that cannot expose DSNs or exception messages."""
    return {"error_type": type(exc).__name__}


@dataclass(frozen=True, slots=True)
class DomainSnapshot:
    """Immutable compiled IR snapshot for a single published domain."""

    domain: str
    version_id: str
    compiled_ir: dict[str, Any]
    tenant_id: str = "default"


class PublishedDomainStore(Protocol):
    """Persistence interface for fetching published domain IR snapshots."""

    async def fetch_all_published(self) -> list[DomainSnapshot]: ...

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None: ...

    async def fetch_published_versions_map(self) -> dict[str, str]: ...


class PostgresPublishedDomainStore:
    """PostgreSQL-backed store querying domains joined with model_versions."""

    def __init__(self, db: MetadataDB) -> None:
        self._db = db

    async def _fetchall(
        self, query: str, params: tuple[Any, ...] = ()
    ) -> list[tuple[Any, ...]]:
        async with self._db.pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(query, params)
            return await cur.fetchall()

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        rows = await self._fetchall(
            """
            SELECT d.name, d.published_version_id::text, mv.compiled_ir, d.tenant_id
            FROM domains d
            JOIN model_versions mv ON mv.id = d.published_version_id
            WHERE d.published_version_id IS NOT NULL
            """
        )
        return [
            DomainSnapshot(
                domain=row[0],
                version_id=row[1],
                compiled_ir=row[2],
                tenant_id=str(row[3]) if row[3] else "default",
            )
            for row in rows
        ]

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        rows = await self._fetchall(
            """
            SELECT d.name, d.published_version_id::text, mv.compiled_ir, d.tenant_id
            FROM domains d
            JOIN model_versions mv ON mv.id = d.published_version_id
            WHERE d.name = %s AND d.published_version_id IS NOT NULL
            """,
            (domain,),
        )
        if not rows:
            return None
        row = rows[0]
        return DomainSnapshot(
            domain=row[0],
            version_id=row[1],
            compiled_ir=row[2],
            tenant_id=str(row[3]) if row[3] else "default",
        )

    async def fetch_published_versions_map(self) -> dict[str, str]:
        rows = await self._fetchall(
            """
            SELECT d.name, d.published_version_id::text
            FROM domains d
            WHERE d.published_version_id IS NOT NULL
            """
        )
        return {row[0]: row[1] for row in rows}


class DomainIRCache:
    """In-memory per-pod IR cache synced via startup warm-up, LISTEN/NOTIFY, and polling."""

    def __init__(
        self,
        store: PublishedDomainStore,
        listen_dsn: str | None,
        channel: str = "domain_published",
        poll_interval_sec: int = 30,
    ) -> None:
        self._store = store
        self._listen_dsn = listen_dsn
        self._channel = channel
        self._poll_interval_sec = poll_interval_sec
        self._domains: dict[str, DomainSnapshot] = {}
        self._is_ready = False
        self._listener_healthy = listen_dsn is None
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def is_ready(self) -> bool:
        return self._is_ready

    @property
    def listener_healthy(self) -> bool:
        return self._listener_healthy

    def get(self, domain: str) -> DomainSnapshot | None:
        return self._domains.get(domain)

    def snapshots(self) -> dict[str, DomainSnapshot]:
        """Return a shallow snapshot mapping of currently cached domains."""
        return dict(self._domains)

    async def warm_up(self) -> None:
        snapshots = await self._store.fetch_all_published()
        self._domains = {snap.domain: snap for snap in snapshots}
        self._is_ready = True

    async def start(self) -> None:
        await self.warm_up()
        if self._listen_dsn:
            self._tasks.append(asyncio.create_task(self._listen_loop(), name="ir-notify"))
        self._tasks.append(asyncio.create_task(self._poll_loop(), name="ir-poll"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    async def handle_notification(self, payload: str) -> None:
        domain = payload.split(":", 1)[0].strip()
        if not domain:
            return
        snap = await self._store.fetch_published_by_domain(domain)
        updated = dict(self._domains)
        if snap is None:
            updated.pop(domain, None)
        else:
            updated[domain] = snap
        self._domains = updated

    async def reconcile_once(self) -> list[str]:
        remote = await self._store.fetch_published_versions_map()
        changed: list[str] = []

        stale = [domain for domain in self._domains if domain not in remote]
        if stale:
            updated = dict(self._domains)
            for domain in stale:
                updated.pop(domain, None)
                changed.append(domain)
            self._domains = updated

        for domain, ver in remote.items():
            current = self._domains.get(domain)
            if current is None or current.version_id != ver:
                snap = await self._store.fetch_published_by_domain(domain)
                if snap is not None:
                    updated = dict(self._domains)
                    updated[domain] = snap
                    self._domains = updated
                    changed.append(domain)
        return changed

    async def _listen_loop(self) -> None:
        assert self._listen_dsn is not None
        listen_stmt = psycopg.sql.SQL("LISTEN {}").format(
            psycopg.sql.Identifier(self._channel)
        )
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    self._listen_dsn, autocommit=True
                ) as conn:
                    await conn.execute(listen_stmt)
                    self._listener_healthy = True
                    async for notify in conn.notifies():
                        await self.handle_notification(notify.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — background sync loop must survive transient errors
                self._listener_healthy = False
                logger.warning("ir_notify_reconnect", **_safe_error_context(exc))
                await asyncio.sleep(2)

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval_sec)
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — background poll loop must survive transient errors
                logger.warning("ir_poll_failed", **_safe_error_context(exc))
