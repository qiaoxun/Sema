# Spec 01 System Foundation Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use executing-plans to implement this plan task-by-task.

**Goal:** Build the runnable Spec 01 (`01-architecture.md`) system foundation—package scaffolding, typed config, bounded `anyio` CPU offloader, `MetaDB` + `LISTEN/NOTIFY` IR cache, FastAPI + `/healthz` + `/readyz`, `stateless_http=True` MCP server, dual-mode `mcp_stdio.py`, `semanticctl` CLI skeleton, and Dockerfile.

**Architecture:** Stateless multi-replica FastAPI control plane backed by PostgreSQL (`psycopg` v3 async) for metadata, `LISTEN/NOTIFY` (`domain_published`) + 30s polling for per-pod IR cache consistency, and `anyio` threadpool offloading for CPU-bound compilation/tokenization. MCP Streamable HTTP runs with `stateless_http=True`, while `mcp_stdio.py` defaults to a thin HTTPS proxy (keeping `SL_MASTER_KEY` and DB pools server-side) with an optional `--local` dev mode.

**Tech Stack:** Python 3.12 · FastAPI · Pydantic v2 (`pydantic-settings`) · Official `mcp` Python SDK (`FastMCP`) · `psycopg[binary,pool]` · `anyio` · `httpx` · `typer` · `structlog` · `prometheus-client` · `pytest` / `pytest-asyncio`

---

### Task 1: Initialize Git, Package Scaffolding & Typed `Settings`

**Files:**
- Create: `pyproject.toml`
- Create: `src/semantic_layer/__init__.py`
- Create: `src/semantic_layer/config.py`
- Create: `tests/unit/test_config.py`

**Step 1: Initialize repository and package directory skeleton**

```bash
git init
mkdir -p src/semantic_layer/{cli,auth,domain,compiler,execution/drivers,retrieval,storage,api} \
         tests/{unit,integration,evals} alembic docker charts/semantic-layer
touch src/semantic_layer/__init__.py \
      src/semantic_layer/cli/__init__.py \
      src/semantic_layer/auth/__init__.py \
      src/semantic_layer/domain/__init__.py \
      src/semantic_layer/compiler/__init__.py \
      src/semantic_layer/execution/__init__.py \
      src/semantic_layer/execution/drivers/__init__.py \
      src/semantic_layer/retrieval/__init__.py \
      src/semantic_layer/storage/__init__.py \
      src/semantic_layer/api/__init__.py
```

**Step 2: Write `pyproject.toml`**

```toml
[build-system]
requires = ["hatchling>=1.25.0"]
build-backend = "hatchling.build"

[project]
name = "semantic-layer"
version = "0.1.0"
description = "Deterministic semantic layer & query compiler for AI Agents"
requires-python = ">=3.12"
dependencies = [
    "fastapi>=0.115.0",
    "uvicorn[standard]>=0.32.0",
    "pydantic>=2.9.0",
    "pydantic-settings>=2.6.0",
    "mcp>=1.3.0",
    "sqlglot>=25.0.0",
    "psycopg[binary,pool]>=3.2.0",
    "asyncmy>=0.2.9",
    "jieba>=0.42.1",
    "typer>=0.13.0",
    "httpx>=0.27.2",
    "cryptography>=43.0.0",
    "structlog>=24.4.0",
    "prometheus-client>=0.21.0",
    "opentelemetry-api>=1.28.0",
    "opentelemetry-sdk>=1.28.0",
    "anyio>=4.6.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.3.0",
    "pytest-asyncio>=0.24.0",
    "ruff>=0.7.0",
]

[project.scripts]
semanticctl = "semantic_layer.cli.semanticctl:app"
semantic-layer-mcp = "semantic_layer.mcp_stdio:main"

[tool.hatch.build.targets.wheel]
packages = ["src/semantic_layer"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
```

**Step 3: Write failing config test (`tests/unit/test_config.py`)**

```python
import pytest
from pydantic import ValidationError

from semantic_layer.config import Settings


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SL_META_DB_DSN", "postgresql://sl:sl@localhost:5432/sl_meta")
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")

    cfg = Settings()
    assert cfg.cpu_threadpool_workers >= 4
    assert cfg.ir_cache_poll_interval_sec == 30
    assert cfg.embed_timeout_ms == 250
    assert cfg.mcp_stateless_http is True


def test_settings_rejects_empty_db_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_META_DB_DSN", raising=False)
    monkeypatch.setenv("SL_MASTER_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
    with pytest.raises(ValidationError):
        Settings()
```

**Step 4: Run test to verify it fails**

Run: `pytest tests/unit/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.config'`

**Step 5: Implement `src/semantic_layer/config.py`**

```python
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SL_", env_file=".env", extra="ignore")

    app_name: str = "semantic-layer"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # Internal PostgreSQL + pgvector metadata store
    meta_db_dsn: SecretStr = Field(...)
    meta_db_min_pool_size: int = Field(default=2, ge=1)
    meta_db_max_pool_size: int = Field(default=16, ge=2)

    # AES-256-GCM envelope master key (base64 32 bytes)
    master_key: SecretStr = Field(...)

    # Multi-pod IR cache synchronization
    ir_cache_channel: str = "domain_published"
    ir_cache_poll_interval_sec: int = Field(default=30, ge=5)

    # Bounded anyio threadpool for CPU-bound SQLGlot / Yen / jieba work
    cpu_threadpool_workers: int = Field(default=16, ge=2, le=128)

    # Embedding service & circuit breaker (Sec 5)
    embed_base_url: str = "http://localhost:8080/v1"
    embed_model: str = "BAAI/bge-m3"
    embed_api_key: SecretStr | None = None
    embed_timeout_ms: int = Field(default=250, ge=50)
    embed_circuit_fail_threshold: int = Field(default=5, ge=1)
    embed_circuit_reset_sec: int = Field(default=30, ge=5)

    # MCP Transport
    mcp_stateless_http: bool = True
```

**Step 6: Run test to verify it passes & commit**

Run: `pytest tests/unit/test_config.py -v`
Expected: PASS (2 passed)

```bash
git add pyproject.toml src/semantic_layer/__init__.py src/semantic_layer/config.py tests/unit/test_config.py
git commit -m "chore: scaffold project layout and typed Settings"
```

---

### Task 2: Bounded `anyio` CPU Compute Offloader & Observability Setup

**Files:**
- Create: `src/semantic_layer/compute.py`
- Create: `src/semantic_layer/observability.py`
- Create: `tests/unit/test_compute.py`

**Step 1: Write failing test (`tests/unit/test_compute.py`)**

```python
import threading

import pytest

from semantic_layer.compute import ComputeExecutor


@pytest.mark.asyncio
async def test_compute_executor_runs_in_worker_thread() -> None:
    main_tid = threading.get_ident()
    executor = ComputeExecutor(max_workers=4)

    def cpu_work(x: int, y: int) -> tuple[int, int]:
        return x + y, threading.get_ident()

    total, worker_tid = await executor.run(cpu_work, 20, 22)
    assert total == 42
    assert worker_tid != main_tid
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_compute.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.compute'`

**Step 3: Implement `src/semantic_layer/compute.py` and `src/semantic_layer/observability.py`**

`src/semantic_layer/compute.py`:
```python
from collections.abc import Callable
from functools import partial
from typing import ParamSpec, TypeVar

import anyio

P = ParamSpec("P")
R = TypeVar("R")


class ComputeExecutor:
    """Offloads CPU-bound SQLGlot/Yen/jieba work off the asyncio event loop."""

    def __init__(self, max_workers: int = 16) -> None:
        self._limiter = anyio.CapacityLimiter(max_workers)

    async def run(self, fn: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
        call = partial(fn, *args, **kwargs)
        return await anyio.to_thread.run_sync(call, limiter=self._limiter)
```

`src/semantic_layer/observability.py`:
```python
import logging

import structlog
from prometheus_client import Counter, Histogram

TOOL_CALLS_TOTAL = Counter(
    "sl_tool_calls_total",
    "Total semantic layer tool invocations",
    ["tool", "transport", "status", "error_code"],
)
COMPILE_DURATION_SECONDS = Histogram(
    "sl_compile_duration_seconds",
    "DSL-to-SQL compilation duration",
    ["domain", "dialect"],
)
RETRIEVAL_DURATION_SECONDS = Histogram(
    "sl_retrieval_duration_seconds",
    "Hybrid retrieval duration",
    ["domain"],
)


def configure_logging(level: str = "INFO") -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
    )
```

**Step 4: Run test to verify it passes & commit**

Run: `pytest tests/unit/test_compute.py -v`
Expected: PASS

```bash
git add src/semantic_layer/compute.py src/semantic_layer/observability.py tests/unit/test_compute.py
git commit -m "feat: add bounded anyio ComputeExecutor and observability setup"
```

---

### Task 3: `MetadataDB` Wrapper & Multi-Pod `DomainIRCache` (`LISTEN/NOTIFY` + Warm-up)

**Files:**
- Create: `src/semantic_layer/storage/db.py`
- Create: `src/semantic_layer/storage/ir_cache.py`
- Create: `tests/unit/test_ir_cache.py`

**Step 1: Write failing unit tests (`tests/unit/test_ir_cache.py`)**

```python
import asyncio
from dataclasses import dataclass

import pytest

from semantic_layer.storage.ir_cache import DomainIRCache, DomainSnapshot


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
    await cache.warm_up()

    assert cache.is_ready is True
    assert cache.get("sales").version_id == "v1"

    store.versions["sales"] = DomainSnapshot(
        domain="sales", version_id="v2", compiled_ir={"metrics": ["gmv", "aov"]}
    )
    await cache.handle_notification("sales:v2")
    assert cache.get("sales").version_id == "v2"
    assert cache.get("sales").compiled_ir == {"metrics": ["gmv", "aov"]}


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
    assert cache.get("sales").version_id == "v3"
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_ir_cache.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'semantic_layer.storage.ir_cache'`

**Step 3: Implement `src/semantic_layer/storage/db.py` and `src/semantic_layer/storage/ir_cache.py`**

`src/semantic_layer/storage/db.py`:
```python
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
            async with self._pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT 1")
                    row = await cur.fetchone()
                    return row == (1,)
        except Exception:
            return False
```

`src/semantic_layer/storage/ir_cache.py`:
```python
import asyncio
import contextlib
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DomainSnapshot:
    domain: str
    version_id: str
    compiled_ir: dict[str, Any]


class PublishedDomainStore(Protocol):
    async def fetch_all_published(self) -> list[DomainSnapshot]: ...
    async def fetch_published_by_domain(self, domain: str) -> DomainSnapshot | None: ...
    async def fetch_published_versions_map(self) -> dict[str, str]: ...


class DomainIRCache:
    """In-memory per-pod IR cache synced via startup warm-up, LISTEN/NOTIFY, and 30s polling."""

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
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    self._listen_dsn, autocommit=True
                ) as conn:
                    await conn.execute(f"LISTEN {self._channel}")
                    self._listener_healthy = True
                    async for notify in conn.notifies():
                        await self.handle_notification(notify.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._listener_healthy = False
                logger.warning("ir_notify_reconnect", error=str(exc))
                await asyncio.sleep(2)

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval_sec)
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("ir_poll_failed", error=str(exc))
```

**Step 4: Run test to verify it passes & commit**

Run: `pytest tests/unit/test_ir_cache.py -v`
Expected: PASS (2 passed)

```bash
git add src/semantic_layer/storage/db.py src/semantic_layer/storage/ir_cache.py tests/unit/test_ir_cache.py
git commit -m "feat: add MetadataDB pool and multi-pod DomainIRCache"
```

---

### Task 4: FastAPI App Lifespan, `/healthz`, `/readyz` & Router Mounts

**Files:**
- Create: `src/semantic_layer/api/health.py`
- Create: `src/semantic_layer/api/agent_router.py`
- Create: `src/semantic_layer/api/admin_router.py`
- Create: `src/semantic_layer/main.py`
- Create: `tests/unit/test_health.py`

**Step 1: Write failing health/readiness test (`tests/unit/test_health.py`)**

```python
from fastapi import FastAPI
from fastapi.testclient import TestClient

from semantic_layer.api.health import build_health_router


class FakeDB:
    def __init__(self, ok: bool) -> None:
        self.ok = ok

    async def ping(self) -> bool:
        return self.ok


class FakeCache:
    def __init__(self, ready: bool, listener_ok: bool = True) -> None:
        self.is_ready = ready
        self.listener_healthy = listener_ok


def test_healthz_always_ok() -> None:
    app = FastAPI()
    app.state.meta_db = FakeDB(ok=False)
    app.state.ir_cache = FakeCache(ready=False)
    app.include_router(build_health_router())

    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_readyz_requires_metadb_and_warm_cache() -> None:
    app = FastAPI()
    app.state.meta_db = FakeDB(ok=True)
    app.state.ir_cache = FakeCache(ready=True, listener_ok=True)
    app.include_router(build_health_router())

    client = TestClient(app)
    assert client.get("/readyz").status_code == 200

    app.state.meta_db.ok = False
    assert client.get("/readyz").status_code == 503
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_health.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement health, stub routers, and `main.py`**

`src/semantic_layer/api/health.py`:
```python
from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse


def build_health_router() -> APIRouter:
    router = APIRouter(tags=["health"])

    @router.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        meta_db = getattr(request.app.state, "meta_db", None)
        ir_cache = getattr(request.app.state, "ir_cache", None)
        db_ok = await meta_db.ping() if meta_db is not None else False
        cache_ok = bool(ir_cache and ir_cache.is_ready and ir_cache.listener_healthy)
        if db_ok and cache_ok:
            return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ready"})
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "meta_db": db_ok, "ir_cache": cache_ok},
        )

    return router
```

`src/semantic_layer/api/agent_router.py` & `src/semantic_layer/api/admin_router.py`:
Create minimal `APIRouter(prefix="/api/v1/agent")` and `APIRouter(prefix="/api/v1/admin")` scaffolds ready for Spec 05 handlers.

`src/semantic_layer/main.py`:
Wire `Settings`, `configure_logging()`, `MetadataDB`, `DomainIRCache` (backed by a Postgres `PublishedDomainStore` adapter), `ComputeExecutor`, `FastAPI(lifespan=...)`, `build_health_router()`, `agent_router`, `admin_router`, Prometheus `/metrics`, and the Streamable HTTP MCP mount from Task 5.

**Step 4: Run test to verify it passes & commit**

Run: `pytest tests/unit/test_health.py -v`
Expected: PASS (2 passed)

```bash
git add src/semantic_layer/api/ src/semantic_layer/main.py tests/unit/test_health.py
git commit -m "feat: add FastAPI app lifespan, healthz, and readyz probes"
```

---

### Task 5: Stateless Streamable HTTP MCP Server (`stateless_http=True`)

**Files:**
- Create: `src/semantic_layer/api/mcp_server.py`
- Modify: `src/semantic_layer/main.py`
- Create: `tests/unit/test_mcp_server.py`

**Step 1: Write failing test (`tests/unit/test_mcp_server.py`)**

```python
import pytest

from semantic_layer.api.mcp_server import create_mcp_server


@pytest.mark.asyncio
async def test_mcp_server_registers_prd_tools_and_stateless_http() -> None:
    mcp = create_mcp_server(stateless_http=True)
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert {
        "search_semantic_assets",
        "get_model_details",
        "lookup_dimension_values",
        "execute_semantic_query",
        "explain_query_lineage",
    }.issubset(tool_names)
    assert mcp.settings.stateless_http is True
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_mcp_server.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/api/mcp_server.py` and mount in `main.py`**

```python
from typing import Any

from mcp.server.fastmcp import FastMCP


def create_mcp_server(stateless_http: bool = True) -> FastMCP:
    mcp = FastMCP("semantic-layer", stateless_http=stateless_http)

    @mcp.tool()
    async def search_semantic_assets(
        query: str, domain: str | None = None, top_k: int = 5
    ) -> dict[str, Any]:
        """Hybrid vector + BM25 search over semantic entities, metrics, glossary, and verified queries."""
        raise NotImplementedError("Wired in Spec 05 retrieval service")

    @mcp.tool()
    async def get_model_details(
        entity_names: list[str] | None = None,
        metric_names: list[str] | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve detailed entity dimensions, role-qualified relationships, metrics, and caveats."""
        raise NotImplementedError("Wired in Spec 05 metadata service")

    @mcp.tool()
    async def lookup_dimension_values(
        entity: str, dimension: str, keyword: str, limit: int = 10
    ) -> dict[str, Any]:
        """Resolve spoken dimension aliases to physical warehouse codes."""
        raise NotImplementedError("Wired in Spec 05 enum lookup service")

    @mcp.tool()
    async def execute_semantic_query(dsl: dict[str, Any]) -> dict[str, Any]:
        """Compile and execute a deterministic Semantic Query DSL request."""
        raise NotImplementedError("Wired in Spec 03/04 compiler & execution engine")

    @mcp.tool()
    async def explain_query_lineage(query_id: str) -> dict[str, Any]:
        """Return physical tables, formulas, applied filters, and SQL for a past query_id (P1)."""
        raise NotImplementedError("P1 lineage endpoint")

    return mcp
```

Mount `app.mount("/mcp", mcp.streamable_http_app())` inside `src/semantic_layer/main.py` (with `mcp.session_manager.run()` entered in FastAPI lifespan).

**Step 4: Run test to verify it passes & commit**

Run: `pytest tests/unit/test_mcp_server.py -v`
Expected: PASS

```bash
git add src/semantic_layer/api/mcp_server.py src/semantic_layer/main.py tests/unit/test_mcp_server.py
git commit -m "feat: add stateless Streamable HTTP MCP server with 5 PRD tools"
```

---

### Task 6: Dual-Mode `mcp_stdio.py` (Remote HTTPS Proxy Default / `--local` Dev Mode)

**Files:**
- Create: `src/semantic_layer/mcp_stdio.py`
- Create: `tests/unit/test_mcp_stdio.py`

**Step 1: Write failing tests (`tests/unit/test_mcp_stdio.py`)**

```python
import pytest

from semantic_layer.mcp_stdio import StdioConfig, load_stdio_config


def test_proxy_mode_requires_server_url_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_SERVER_URL", raising=False)
    with pytest.raises(ValueError, match="SL_SERVER_URL"):
        load_stdio_config(mode="proxy")

    monkeypatch.setenv("SL_SERVER_URL", "https://sl.internal")
    monkeypatch.setenv("SL_AUTH_TOKEN", "jwt-token-123")
    cfg = load_stdio_config(mode="proxy")
    assert isinstance(cfg, StdioConfig)
    assert cfg.mode == "proxy"
    assert cfg.server_url == "https://sl.internal"


def test_local_mode_requires_pinned_tenant_and_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SL_STDIO_TENANT_ID", raising=False)
    monkeypatch.delenv("SL_STDIO_USER_ID", raising=False)
    with pytest.raises(ValueError, match="SL_STDIO_TENANT_ID"):
        load_stdio_config(mode="local")

    monkeypatch.setenv("SL_STDIO_TENANT_ID", "t_acme")
    monkeypatch.setenv("SL_STDIO_USER_ID", "u_dev")
    cfg = load_stdio_config(mode="local")
    assert cfg.tenant_id == "t_acme"
    assert cfg.user_id == "u_dev"
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_mcp_stdio.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/mcp_stdio.py`**

Implement `load_stdio_config(mode: Literal["proxy", "local"])`, an `httpx.AsyncClient` tool forwarder to `/api/v1/agent/tools/{tool_name}` with `Authorization: Bearer <SL_AUTH_TOKEN>` in `"proxy"` mode, and process-pinned `CallerContext` wiring in `"local"` mode, launched via `argparse` (`--mode proxy|local`) calling `mcp.run(transport="stdio")`.

**Step 4: Run test to verify it passes & commit**

Run: `pytest tests/unit/test_mcp_stdio.py -v`
Expected: PASS (2 passed)

```bash
git add src/semantic_layer/mcp_stdio.py tests/unit/test_mcp_stdio.py
git commit -m "feat: add dual-mode mcp_stdio entrypoint (proxy default / --local)"
```

---

### Task 7: `semanticctl` CLI Skeleton & Multi-Stage `Dockerfile`

**Files:**
- Create: `src/semantic_layer/cli/semanticctl.py`
- Create: `docker/Dockerfile`
- Create: `tests/unit/test_cli.py`

**Step 1: Write failing CLI test (`tests/unit/test_cli.py`)**

```python
from typer.testing import CliRunner

from semantic_layer.cli.semanticctl import app


def test_semanticctl_help_lists_core_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("validate", "apply", "export", "crawl"):
        assert cmd in result.stdout
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_cli.py -v`
Expected: FAIL with `ModuleNotFoundError`

**Step 3: Implement `src/semantic_layer/cli/semanticctl.py` and `docker/Dockerfile`**

`src/semantic_layer/cli/semanticctl.py`:
```python
from pathlib import Path

import typer

app = typer.Typer(name="semanticctl", help="SemanticLayer GitOps & admin CLI")


@app.command()
def validate(path: Path = typer.Argument(..., help="Domain YAML file or directory")) -> None:
    """Run FR-203 static model validation."""
    typer.echo(f"Validating {path} (validator wired in Spec 02)")


@app.command()
def apply(
    domain: str = typer.Argument(...),
    path: Path = typer.Argument(...),
    server_url: str = typer.Option("http://localhost:8000", envvar="SL_SERVER_URL"),
) -> None:
    """Publish a domain YAML bundle via Admin API."""
    typer.echo(f"Applying {domain} from {path} to {server_url}")


@app.command()
def export(
    domain: str = typer.Argument(...),
    out: Path = typer.Option(Path("./domain.yaml")),
    server_url: str = typer.Option("http://localhost:8000", envvar="SL_SERVER_URL"),
) -> None:
    """Export canonical YAML SSOT from server."""
    typer.echo(f"Exporting {domain} from {server_url} to {out}")


@app.command()
def crawl(
    datasource: str = typer.Argument(...),
    schema: list[str] = typer.Option(..., "--schema"),
    server_url: str = typer.Option("http://localhost:8000", envvar="SL_SERVER_URL"),
) -> None:
    """Trigger FR-102 schema metadata crawl."""
    typer.echo(f"Crawling {datasource} schemas={schema} via {server_url}")
```

`docker/Dockerfile`:
```dockerfile
FROM python:3.12-slim AS builder
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app
COPY --from=builder /install /usr/local
COPY alembic ./alembic
USER appuser
EXPOSE 8000
CMD ["uvicorn", "semantic_layer.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

**Step 4: Run full unit test suite & commit**

Run: `pytest tests/unit -v`
Expected: All Spec 01 unit tests PASS

```bash
git add src/semantic_layer/cli/semanticctl.py docker/Dockerfile tests/unit/test_cli.py
git commit -m "feat: add semanticctl CLI skeleton and multi-stage Dockerfile"
```
