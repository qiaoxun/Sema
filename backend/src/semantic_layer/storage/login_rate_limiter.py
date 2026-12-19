from __future__ import annotations

import hashlib
import hmac

from semantic_layer.retrieval.rate_limiter import RateLimitExceeded
from semantic_layer.storage.db import MetadataDB


class PostgresLoginRateLimiter:
    """Cross-worker token bucket for password login, keyed by HMACed client IP."""

    def __init__(
        self,
        meta_db: MetadataDB,
        *,
        capacity: int,
        refill_per_sec: float,
        key: str,
        retention_sec: int = 3600,
    ) -> None:
        if capacity < 1 or refill_per_sec <= 0 or not key:
            raise ValueError("rate limiter capacity, refill rate, and key must be valid")
        self._db = meta_db
        self._capacity = capacity
        self._refill_per_sec = float(refill_per_sec)
        self._key = key.encode("utf-8")
        self._retention_sec = max(60, retention_sec)

    def _bucket_key(self, key: str) -> str:
        return hmac.new(self._key, key.encode("utf-8"), hashlib.sha256).hexdigest()

    def update_limits(self, *, capacity: int, refill_per_sec: float) -> None:
        """Update rate limiter capacity and refill rate in place."""
        if capacity < 1 or refill_per_sec <= 0:
            raise ValueError("rate limiter capacity and refill rate must be valid")
        self._capacity = capacity
        self._refill_per_sec = float(refill_per_sec)

    async def consume(self, key: str, *, tokens: int = 1) -> None:
        if tokens < 1:
            raise ValueError("tokens must be >= 1")
        if tokens > self._capacity:
            raise RateLimitExceeded((tokens - self._capacity) / self._refill_per_sec)

        bucket_key = self._bucket_key(key)
        retry_after: float | None = None
        async with self._db.pool.connection() as conn, conn.transaction():  # noqa: SIM117
            async with conn.cursor() as cur:
                await cur.execute(
                    """INSERT INTO login_rate_limits (bucket_key, tokens, updated_at)
                    VALUES (%s, %s, clock_timestamp())
                    ON CONFLICT (bucket_key) DO UPDATE SET
                        tokens = LEAST(
                            %s,
                            login_rate_limits.tokens + GREATEST(
                                0,
                                EXTRACT(EPOCH FROM (clock_timestamp() - login_rate_limits.updated_at)) * %s
                            )
                        ),
                        updated_at = GREATEST(login_rate_limits.updated_at, clock_timestamp())
                    RETURNING tokens""",
                    (bucket_key, self._capacity, self._capacity, self._refill_per_sec),
                )
                row = await cur.fetchone()
                available = float(row[0])
                if available >= tokens:
                    await cur.execute(
                        "UPDATE login_rate_limits SET tokens = %s, "
                        "updated_at = GREATEST(updated_at, clock_timestamp()) "
                        "WHERE bucket_key = %s",
                        (available - tokens, bucket_key),
                    )
                else:
                    retry_after = (tokens - available) / self._refill_per_sec
                await cur.execute(
                    "DELETE FROM login_rate_limits WHERE updated_at < "
                    "now() - (%s * interval '1 second')",
                    (self._retention_sec,),
                )
        if retry_after is not None:
            raise RateLimitExceeded(retry_after)
