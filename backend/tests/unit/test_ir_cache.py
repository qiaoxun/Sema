from dataclasses import dataclass

import pytest

from semantic_layer.storage.ir_cache import (
    DomainIRCache,
    DomainSnapshot,
    _safe_error_context,
)


def test_safe_error_context_does_not_include_exception_message() -> None:
    secret = "postgresql://user:password@example.test/db"

    context = _safe_error_context(RuntimeError(secret))

    assert context == {"error_type": "RuntimeError"}
    assert secret not in str(context)


@dataclass
class FakeDomainStore:
    versions: dict[str, DomainSnapshot]

    async def fetch_all_published(self) -> list[DomainSnapshot]:
        return list(self.versions.values())

    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None:
        return self.versions.get(domain)

    async def fetch_published_versions_map(self) -> dict[str, str]:
        return {k: v.version_id for k, v in self.versions.items()}


@pytest.mark.asyncio
async def test_ir_cache_startup_warmup_and_notify_reload() -> None:
    store = FakeDomainStore(
        versions={
            "sales": DomainSnapshot(
                domain="sales", version_id="v1", compiled_ir={"metrics": ["gmv"]}
            )
        }
    )
    cache = DomainIRCache(store=store, listen_dsn=None, poll_interval_sec=30)
    assert cache.is_ready is False

    await cache.warm_up()

    assert cache.is_ready is True
    snap = cache.get("sales")
    assert snap is not None
    assert snap.version_id == "v1"

    store.versions["sales"] = DomainSnapshot(
        domain="sales", version_id="v2", compiled_ir={"metrics": ["gmv", "aov"]}
    )
    await cache.handle_notification("sales:v2")
    updated = cache.get("sales")
    assert updated is not None
    assert updated.version_id == "v2"
    assert updated.compiled_ir == {"metrics": ["gmv", "aov"]}


@pytest.mark.asyncio
async def test_ir_cache_notify_deletes_when_store_returns_none() -> None:
    store = FakeDomainStore(
        versions={"sales": DomainSnapshot("sales", "v1", {"metrics": ["gmv"]})}
    )
    cache = DomainIRCache(store=store, listen_dsn=None, poll_interval_sec=30)
    await cache.warm_up()
    assert cache.get("sales") is not None

    del store.versions["sales"]
    await cache.handle_notification("sales:v2")
    assert cache.get("sales") is None


@pytest.mark.asyncio
async def test_ir_cache_poll_reconciles_missed_notify() -> None:
    store = FakeDomainStore(
        versions={"sales": DomainSnapshot("sales", "v1", {"metrics": ["gmv"]})}
    )
    cache = DomainIRCache(store=store, listen_dsn=None, poll_interval_sec=30)
    await cache.warm_up()

    store.versions["sales"] = DomainSnapshot("sales", "v3", {"metrics": ["net_gmv"]})
    reloaded = await cache.reconcile_once()
    assert reloaded == ["sales"]
    snap = cache.get("sales")
    assert snap is not None
    assert snap.version_id == "v3"
    assert snap.compiled_ir == {"metrics": ["net_gmv"]}
