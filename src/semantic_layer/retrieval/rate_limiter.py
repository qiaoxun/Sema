from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class RateLimitExceeded(Exception):
    """Raised when a caller exhausts the live-lookup token bucket."""

    def __init__(self, retry_after_sec: float, message: str | None = None) -> None:
        self.retry_after_sec = max(0.0, float(retry_after_sec))
        super().__init__(
            message or f"Rate limit exceeded; retry after {self.retry_after_sec:.2f}s"
        )


@runtime_checkable
class RateLimiter(Protocol):
    """Async rate limiter seam for Tier 2 live dimension lookups."""

    async def consume(self, key: str, *, tokens: int = 1) -> None: ...


@dataclass(slots=True)
class _Bucket:
    tokens: float
    last_refill: float


class InMemoryRateLimiter:
    """Thread-safe in-memory token-bucket rate limiter with injectable monotonic clock."""

    def __init__(
        self,
        *,
        capacity: int = 10,
        refill_per_sec: float = 10 / 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        if refill_per_sec <= 0:
            raise ValueError("refill_per_sec must be > 0")
        self._capacity = capacity
        self._refill_per_sec = float(refill_per_sec)
        self._clock = clock or time.monotonic
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    async def consume(self, key: str, *, tokens: int = 1) -> None:
        """Consume ``tokens`` from ``key``'s bucket or raise ``RateLimitExceeded``."""
        if tokens < 1:
            raise ValueError("tokens must be >= 1")
        if tokens > self._capacity:
            raise RateLimitExceeded(
                retry_after_sec=(tokens - self._capacity) / self._refill_per_sec
            )

        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(tokens=float(self._capacity), last_refill=now)
                self._buckets[key] = bucket
            else:
                elapsed = max(0.0, now - bucket.last_refill)
                bucket.tokens = min(
                    float(self._capacity),
                    bucket.tokens + elapsed * self._refill_per_sec,
                )
                bucket.last_refill = now

            if bucket.tokens >= tokens:
                bucket.tokens -= tokens
                return

            deficit = tokens - bucket.tokens
            retry_after_sec = deficit / self._refill_per_sec
            raise RateLimitExceeded(retry_after_sec=retry_after_sec)


__all__ = [
    "InMemoryRateLimiter",
    "RateLimitExceeded",
    "RateLimiter",
]
