import asyncio
import threading
import time

import pytest

from semantic_layer.compute import ComputeExecutor


@pytest.mark.asyncio
async def test_compute_executor_runs_in_worker_thread() -> None:
    main_tid = threading.get_ident()
    executor = ComputeExecutor(max_workers=4)

    def cpu_work(x: int, y: int, *, scale: int = 1) -> tuple[int, int]:
        return (x + y) * scale, threading.get_ident()

    total, worker_tid = await executor.run(cpu_work, 20, 22, scale=2)
    assert total == 84
    assert worker_tid != main_tid


@pytest.mark.asyncio
async def test_compute_executor_respects_bounded_concurrency() -> None:
    max_workers = 2
    executor = ComputeExecutor(max_workers=max_workers)
    lock = threading.Lock()
    active = 0
    peak_active = 0

    def blocking_work(item: int) -> int:
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        try:
            time.sleep(0.05)
            return item * 2
        finally:
            with lock:
                active -= 1

    results = await asyncio.gather(*(executor.run(blocking_work, i) for i in range(6)))
    assert results == [0, 2, 4, 6, 8, 10]
    assert 1 <= peak_active <= max_workers


def test_compute_executor_rejects_non_positive_workers() -> None:
    with pytest.raises(ValueError, match="max_workers must be >= 1"):
        ComputeExecutor(max_workers=0)

