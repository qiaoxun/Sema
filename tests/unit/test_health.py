from fastapi import FastAPI
from fastapi.testclient import TestClient

from semantic_layer.api.health import build_health_router
from semantic_layer.main import create_app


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
    app.state.ir_cache = FakeCache(ready=False, listener_ok=False)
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
    resp = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready"}

    app.state.meta_db.ok = False
    assert client.get("/readyz").status_code == 503

    app.state.meta_db.ok = True
    app.state.ir_cache.is_ready = False
    assert client.get("/readyz").status_code == 503

    app.state.ir_cache.is_ready = True
    app.state.ir_cache.listener_healthy = False
    assert client.get("/readyz").status_code == 503


def test_app_metrics_and_routers_mounted() -> None:
    app = create_app()
    client = TestClient(app)

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert "text/plain" in metrics_resp.headers["content-type"]

    health_resp = client.get("/healthz")
    assert health_resp.status_code == 200
    assert health_resp.json() == {"status": "ok"}

    agent_ping = client.get("/api/v1/agent/ping")
    assert agent_ping.status_code == 401

    admin_ping = client.get("/api/v1/admin/ping")
    assert admin_ping.status_code == 401
