from collections.abc import Callable
from functools import partial
from typing import ParamSpec, TypeVar

import anyio

P = ParamSpec("P")
R = TypeVar("R")


class ComputeExecutor:
    """Offloads CPU-bound SQLGlot/Yen/jieba work off the asyncio event loop."""

    def __init__(self, max_workers: int = 16) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self._limiter = anyio.CapacityLimiter(max_workers)

    async def run(self, fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
        """Execute a synchronous callable in a bounded worker thread."""
        call = partial(fn, *args, **kwargs)
        return await anyio.to_thread.run_sync(call, limiter=self._limiter)
