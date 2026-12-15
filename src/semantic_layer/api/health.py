from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse


def build_health_router() -> APIRouter:
    """Create liveness and readiness probe routes."""
    router = APIRouter(tags=["health"])

    @router.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness probe that reports process health without external dependencies."""
        return {"status": "ok"}

    @router.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        """Readiness probe requiring reachable MetadataDB and a warm, synced IR cache."""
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
