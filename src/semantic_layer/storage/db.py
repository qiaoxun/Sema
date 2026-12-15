import psycopg
from psycopg_pool import AsyncConnectionPool


class MetadataDB:
    """Dedicated async connection pool for internal PostgreSQL + pgvector metadata."""

    def __init__(self, dsn: str, min_size: int = 2, max_size: int = 16) -> None:
        self._dsn = dsn
        self._pool = AsyncConnectionPool(
            conninfo=dsn, min_size=min_size, max_size=max_size, open=False
        )

    @property
    def dsn(self) -> str:
        return self._dsn

    @property
    def pool(self) -> AsyncConnectionPool:
        return self._pool

    async def open(self) -> None:
        await self._pool.open(wait=True)

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> bool:
        try:
            async with self._pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT 1")
                row = await cur.fetchone()
                return row == (1,)
        except (psycopg.Error, OSError, TimeoutError):
            return False
