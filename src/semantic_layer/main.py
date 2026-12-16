from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from semantic_layer.api.admin_router import router as admin_router
from semantic_layer.api.agent_router import router as agent_router
from semantic_layer.api.health import build_health_router
from semantic_layer.api.mcp_server import (
    SqlRedactionMiddleware,
    create_mcp_http_app,
    create_mcp_server,
)
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.compute import ComputeExecutor
from semantic_layer.config import Settings
from semantic_layer.execution.executor import QueryExecutor
from semantic_layer.observability import configure_logging, metrics_response
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.retrieval.enum_lookup import EnumLookupService
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.retrieval.search import (
    HybridSearchService,
    PostgresSemanticAssetStore,
)
from semantic_layer.service.agent_service import AgentToolService
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.ir_cache import DomainIRCache, PostgresPublishedDomainStore


class _McpRootPathAdapter:
    """Forward exact /mcp requests to the mounted Starlette sub-app at '/' without 307."""

    def __init__(self, asgi_app: ASGIApp) -> None:
        self._app = asgi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._app({**scope, "path": "/"}, receive, send)


def _build_agent_service(
    *,
    active_settings: Settings,
    meta_db: MetadataDB,
    ir_cache: DomainIRCache,
    compute_executor: ComputeExecutor,
) -> tuple[AgentToolService, EmbeddingClient, InMemoryRateLimiter]:
    """Assemble the unified AgentToolService with retrieval and compilation dependencies."""
    embedding_client = EmbeddingClient.from_settings(active_settings)
    asset_store = PostgresSemanticAssetStore(meta_db)
    search_service = HybridSearchService(
        ir_cache=ir_cache,
        asset_store=asset_store,
        embedding_client=embedding_client,
        w_vec=active_settings.search_w_vec,
        w_bm25=active_settings.search_w_bm25,
    )
    model_details_service = ModelDetailsService(ir_cache)
    rate_limiter = InMemoryRateLimiter()
    enum_lookup_service = EnumLookupService(
        ir_cache=ir_cache,
        rate_limiter=rate_limiter,
    )
    service = AgentToolService(
        ir_cache=ir_cache,
        search_service=search_service,
        model_details_service=model_details_service,
        enum_lookup_service=enum_lookup_service,
        compiler_pipeline=CompilerPipeline(),
        compute_executor=compute_executor,
        query_executor=QueryExecutor(),
    )
    return service, embedding_client, rate_limiter


def create_app(
    settings: Settings | None = None,
    *,
    agent_service: AgentToolService | None = None,
) -> FastAPI:
    """Build the FastAPI application with lazy Settings resolution during lifespan."""
    if settings is not None:
        configure_logging(settings.log_level)

    app_holder: list[FastAPI] = []
    mcp = create_mcp_server(
        settings=settings,
        service_provider=lambda: (
            getattr(app_holder[0].state, "agent_service", None)
            if app_holder
            else agent_service
        ),
    )
    mcp_app = create_mcp_http_app(
        mcp,
        stateless_http=(
            settings.mcp_stateless_http
            if settings is not None
            else mcp.settings.stateless_http
        ),
        settings=settings,
    )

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
        compute_executor = ComputeExecutor(
            max_workers=active_settings.cpu_threadpool_workers
        )
        live_agent_service, embedding_client, rate_limiter = _build_agent_service(
            active_settings=active_settings,
            meta_db=meta_db,
            ir_cache=ir_cache,
            compute_executor=compute_executor,
        )

        app_instance.state.settings = active_settings
        mcp_app.settings = active_settings
        app_instance.state.meta_db = meta_db
        app_instance.state.ir_cache = ir_cache
        app_instance.state.compute_executor = compute_executor
        app_instance.state.mcp = mcp
        app_instance.state.embedding_client = embedding_client
        app_instance.state.rate_limiter = rate_limiter
        if getattr(app_instance.state, "agent_service", None) is None:
            app_instance.state.agent_service = live_agent_service

        await meta_db.open()
        try:
            await ir_cache.start()
            async with mcp.session_manager.run():
                yield
        finally:
            await ir_cache.stop()
            await meta_db.close()

    application = FastAPI(
        title=settings.app_name if settings is not None else "semantic-layer",
        lifespan=lifespan,
    )
    app_holder.append(application)
    application.state.mcp = mcp
    if settings is not None:
        application.state.settings = settings
    if agent_service is not None:
        application.state.agent_service = agent_service

    application.add_middleware(
        SqlRedactionMiddleware,
        settings=settings,
        rest_only=True,
    )
    application.include_router(build_health_router())
    application.include_router(agent_router)
    application.include_router(admin_router)
    application.add_route(
        "/mcp",
        _McpRootPathAdapter(mcp_app),
        methods=["GET", "POST", "DELETE"],
        include_in_schema=False,
    )
    application.mount("/mcp", mcp_app)

    @application.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Expose Prometheus metrics."""
        return metrics_response()

    return application


app = create_app()
