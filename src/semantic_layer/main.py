from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response

from semantic_layer.api.admin_router import router as admin_router
from semantic_layer.api.agent_router import router as agent_router
from semantic_layer.api.health import build_health_router
from semantic_layer.compute import ComputeExecutor
from semantic_layer.config import Settings
from semantic_layer.observability import configure_logging, metrics_response
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.ir_cache import DomainIRCache, PostgresPublishedDomainStore


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application with lazy Settings resolution during lifespan."""
    if settings is not None:
        configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        active_settings = settings if settings is not None else Settings()
        configure_logging(active_settings.log_level)

        meta_db = MetadataDB(
            dsn=active_settings.meta_db_dsn.get_secret_value(),
            min_size=active_settings.meta_db_min_pool_size,
            max_size=active_settings.meta_db_max_pool_size,
        )
        store = PostgresPublishedDomainStore(meta_db)
        ir_cache = DomainIRCache(
            store=store,
            listen_dsn=active_settings.meta_db_dsn.get_secret_value(),
            channel=active_settings.ir_cache_channel,
            poll_interval_sec=active_settings.ir_cache_poll_interval_sec,
        )
        compute_executor = ComputeExecutor(max_workers=active_settings.cpu_threadpool_workers)

        app_instance.state.settings = active_settings
        app_instance.state.meta_db = meta_db
        app_instance.state.ir_cache = ir_cache
        app_instance.state.compute_executor = compute_executor

        await meta_db.open()
        try:
            await ir_cache.start()
            yield
        finally:
            await ir_cache.stop()
            await meta_db.close()

    application = FastAPI(
        title=settings.app_name if settings is not None else "semantic-layer",
        lifespan=lifespan,
    )
    application.include_router(build_health_router())
    application.include_router(agent_router)
    application.include_router(admin_router)

    @application.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Expose Prometheus metrics."""
        return metrics_response()

    return application


app = create_app()
