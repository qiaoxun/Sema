from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from semantic_layer.agent.runner import AgentRunner
from semantic_layer.api.admin_router import router as admin_router
from semantic_layer.api.agent_router import router as agent_router
from semantic_layer.api.auth_router import router as auth_router
from semantic_layer.api.health import build_health_router
from semantic_layer.api.mcp_server import (
    SqlRedactionMiddleware,
    create_mcp_http_app,
    create_mcp_server,
)
from semantic_layer.auth.crypto import CredentialCipher
from semantic_layer.compiler.pipeline import CompilerPipeline
from semantic_layer.compute import ComputeExecutor
from semantic_layer.config import Settings, resolve_cors_allowed_origins
from semantic_layer.execution.executor import QueryExecutor
from semantic_layer.execution.pool_manager import DatasourcePoolManager
from semantic_layer.observability import (
    POOL_IN_USE_CONNECTIONS,
    TraceIdMiddleware,
    configure_logging,
    init_tracing,
    metrics_response,
)
from semantic_layer.retrieval.embeddings import EmbeddingClient
from semantic_layer.retrieval.enum_lookup import (
    EnumLookupService,
    WarehouseAdapterResolver,
)
from semantic_layer.retrieval.model_details import ModelDetailsService
from semantic_layer.retrieval.rate_limiter import InMemoryRateLimiter
from semantic_layer.retrieval.search import (
    HybridSearchService,
    PostgresSemanticAssetStore,
)
from semantic_layer.service.agent_service import AgentToolService, AuditSink
from semantic_layer.storage.admin_audit import AdminAuditStore
from semantic_layer.storage.agent_conversations import AgentConversationStore
from semantic_layer.storage.audit import AsyncPostgresAuditSink, PostgresAuditQueryStore
from semantic_layer.storage.crawler import SchemaCrawler
from semantic_layer.storage.datasources import PostgresDatasourceStore
from semantic_layer.storage.db import MetadataDB
from semantic_layer.storage.enum_store import PostgresEnumSampleStore
from semantic_layer.storage.ir_cache import DomainIRCache, PostgresPublishedDomainStore
from semantic_layer.storage.login_rate_limiter import PostgresLoginRateLimiter
from semantic_layer.storage.mcp_tokens import McpTokenStore
from semantic_layer.storage.migrations import MigrationRunner
from semantic_layer.storage.publisher import ModelPublisher
from semantic_layer.storage.system_settings import (
    SystemSettingsStore,
    SystemSettingsSync,
    apply_runtime_settings,
)
from semantic_layer.storage.user_management import UserManagementStore
from semantic_layer.storage.users import PostgresUserStore, ensure_bootstrap_admin

logger = structlog.get_logger(__name__)


class _McpRootPathAdapter:
    """Forward exact /mcp requests to the mounted Starlette sub-app at '/' without 307."""

    def __init__(self, asgi_app: ASGIApp) -> None:
        self._app = asgi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._app({**scope, "path": "/"}, receive, send)


class _SwappableMcpProxy:
    """Delegate mounted /mcp requests to the startup-rebuilt MCP ASGI app."""

    def __init__(self, initial_app: ASGIApp) -> None:
        self.app: ASGIApp = initial_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


class _CorsController:
    """Mutable CORS origin controller updated from persisted settings at boot."""

    def __init__(self, app: ASGIApp, allow_origins: list[str]) -> None:
        self._inner = app
        self._cors: CORSMiddleware = self._build(allow_origins)

    def _build(self, allow_origins: list[str]) -> CORSMiddleware:
        return CORSMiddleware(
            self._inner,
            allow_origins=allow_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Trace-Id"],
        )

    def update_origins(self, allow_origins: list[str]) -> None:
        self._cors = self._build(allow_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._cors(scope, receive, send)


class _DynamicCorsMiddleware:
    """ASGI middleware delegating CORS checks to a shared _CorsController."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allow_origins: list[str],
        holder: list[_CorsController],
    ) -> None:
        controller = _CorsController(app, allow_origins)
        holder.append(controller)
        self._controller = controller

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._controller(scope, receive, send)


def _build_agent_service(
    *,
    active_settings: Settings,
    meta_db: MetadataDB,
    ir_cache: DomainIRCache,
    compute_executor: ComputeExecutor,
    pool_manager: WarehouseAdapterResolver | None = None,
    audit_sink: AuditSink | None = None,
    audit_query_store: PostgresAuditQueryStore | None = None,
) -> tuple[AgentToolService, EmbeddingClient, InMemoryRateLimiter]:
    """Assemble the unified AgentToolService with retrieval, execution, and audit dependencies."""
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
    sample_store = PostgresEnumSampleStore(meta_db)
    enum_lookup_service = EnumLookupService(
        ir_cache=ir_cache,
        sample_store=sample_store,
        rate_limiter=rate_limiter,
        adapter_resolver=pool_manager,
    )
    service = AgentToolService(
        ir_cache=ir_cache,
        search_service=search_service,
        model_details_service=model_details_service,
        enum_lookup_service=enum_lookup_service,
        compiler_pipeline=CompilerPipeline(),
        compute_executor=compute_executor,
        query_executor=QueryExecutor(
            strict_readonly=active_settings.strict_readonly_check,
        ),
        adapter_resolver=pool_manager,
        audit_sink=audit_sink,
        audit_query_store=audit_query_store,
    )
    return service, embedding_client, rate_limiter


def create_app(
    settings: Settings | None = None,
    *,
    agent_service: AgentToolService | None = None,
    agent_runner: AgentRunner | None = None,
    conversation_store: AgentConversationStore | None = None,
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
    initial_mcp_app = create_mcp_http_app(
        mcp,
        stateless_http=(
            settings.mcp_stateless_http
            if settings is not None
            else mcp.settings.stateless_http
        ),
        settings=settings,
        user_store_provider=lambda: (
            getattr(app_holder[0].state, "user_store", None) if app_holder else None
        ),
        mcp_token_store_provider=lambda: (
            getattr(app_holder[0].state, "mcp_token_store", None) if app_holder else None
        ),
    )
    mcp_proxy = _SwappableMcpProxy(initial_mcp_app)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        env_settings = settings if settings is not None else Settings()
        configure_logging(env_settings.log_level)

        meta_db = MetadataDB(
            dsn=env_settings.meta_db_dsn.get_secret_value(),
            min_size=env_settings.meta_db_min_pool_size,
            max_size=env_settings.meta_db_max_pool_size,
        )
        cipher = CredentialCipher.from_settings(env_settings)
        system_settings_store = SystemSettingsStore(meta_db, cipher)

        audit_sink: AsyncPostgresAuditSink | None = None
        pool_manager: DatasourcePoolManager | None = None
        ir_cache: DomainIRCache | None = None
        settings_sync: SystemSettingsSync | None = None

        await meta_db.open()
        try:
            if env_settings.auto_migrate:
                runner = MigrationRunner(meta_db)
                await runner.apply_pending()

            (
                active_settings,
                settings_version,
                _overrides,
                _encrypted_secrets,
                _updated_at,
                _updated_by,
            ) = await system_settings_store.load_effective_settings(env_settings)

            if (
                getattr(meta_db, "pool", None) is not None
                and (
                    active_settings.meta_db_min_pool_size != env_settings.meta_db_min_pool_size
                    or active_settings.meta_db_max_pool_size != env_settings.meta_db_max_pool_size
                )
            ):
                await meta_db.pool.resize(
                    min_size=active_settings.meta_db_min_pool_size,
                    max_size=active_settings.meta_db_max_pool_size,
                )

            configure_logging(active_settings.log_level)
            init_tracing(
                active_settings.otel_service_name,
                active_settings.otel_exporter_otlp_endpoint,
            )

            # Apply persisted CORS and MCP transport settings before serving requests.
            cors_holder: list[_CorsController] = getattr(
                app_instance.state, "cors_holder", []
            )
            if cors_holder:
                cors_holder[0].update_origins(list(active_settings.cors_allowed_origins))
            if settings is None:
                # Reset lazy session manager so streamable_http_app binds persisted MCP transport settings.
                if hasattr(mcp, "_session_manager"):
                    mcp._session_manager = None
                rebuilt_mcp_app = create_mcp_http_app(
                    mcp,
                    stateless_http=active_settings.mcp_stateless_http,
                    settings=active_settings,
                    user_store_provider=lambda: getattr(
                        app_instance.state, "user_store", None
                    ),
                    mcp_token_store_provider=lambda: getattr(
                        app_instance.state, "mcp_token_store", None
                    ),
                )
                mcp_proxy.app = rebuilt_mcp_app
                app_instance.state.mcp_app = rebuilt_mcp_app
            else:
                initial_mcp_app.settings = active_settings
                app_instance.state.mcp_app = initial_mcp_app

            if env_settings.auto_migrate:
                runner = MigrationRunner(meta_db)
                ensure_partitions = getattr(runner, "ensure_monthly_partitions", None)
                if callable(ensure_partitions):
                    await ensure_partitions(
                        retention_days=active_settings.audit_retention_days
                    ) if "retention_days" in getattr(ensure_partitions, "__code__", type("C", (), {"co_varnames": ()})()).co_varnames else await ensure_partitions()
                ensure_admin_partitions = getattr(
                    runner, "ensure_admin_audit_partitions", None
                )
                if callable(ensure_admin_partitions):
                    await ensure_admin_partitions()
                    drop_admin_partitions = getattr(
                        runner, "drop_expired_admin_audit_partitions", None
                    )
                    if callable(drop_admin_partitions):
                        await drop_admin_partitions(
                            retention_days=active_settings.admin_audit_retention_days
                        )

            datasource_store = PostgresDatasourceStore(meta_db, cipher)
            pool_manager = DatasourcePoolManager(
                datasource_store,
                min_size=active_settings.warehouse_pool_min_size,
                max_size=active_settings.warehouse_pool_max_size,
                acquire_timeout_sec=active_settings.warehouse_acquire_timeout_sec,
                strict_readonly=active_settings.strict_readonly_check,
                on_in_use_change=lambda ds, count: POOL_IN_USE_CONNECTIONS.labels(
                    datasource=ds
                ).set(count),
            )
            schema_crawler = SchemaCrawler(meta_db, pool_manager)
            audit_sink = AsyncPostgresAuditSink(
                meta_db,
                queue_maxsize=active_settings.audit_queue_maxsize,
                batch_size=active_settings.audit_batch_size,
                flush_interval_sec=active_settings.audit_flush_interval_sec,
            )
            audit_query_store = PostgresAuditQueryStore(meta_db)
            admin_audit_store = AdminAuditStore(
                meta_db, retention_days=active_settings.admin_audit_retention_days
            )
            user_management_store = UserManagementStore(meta_db)
            user_store = PostgresUserStore(meta_db)
            mcp_token_store = McpTokenStore(meta_db)
            login_rate_limiter = PostgresLoginRateLimiter(
                meta_db,
                capacity=active_settings.login_rate_limit_max_attempts,
                refill_per_sec=(
                    active_settings.login_rate_limit_max_attempts
                    / active_settings.login_rate_limit_window_sec
                ),
                key=active_settings.master_key.get_secret_value(),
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
                pool_manager=pool_manager,
                audit_sink=audit_sink,
                audit_query_store=audit_query_store,
            )
            model_publisher = ModelPublisher(
                meta_db,
                embedding_client=embedding_client,
                ir_cache_channel=active_settings.ir_cache_channel,
            )

            app_instance.state.env_settings = env_settings
            app_instance.state.boot_settings = active_settings
            app_instance.state.settings = active_settings
            app_instance.state.meta_db = meta_db
            app_instance.state.cipher = cipher
            app_instance.state.system_settings_store = system_settings_store
            app_instance.state.datasource_store = datasource_store
            app_instance.state.pool_manager = pool_manager
            app_instance.state.schema_crawler = schema_crawler
            app_instance.state.model_publisher = model_publisher
            app_instance.state.audit_sink = audit_sink
            app_instance.state.audit_query_store = audit_query_store
            app_instance.state.admin_audit_store = admin_audit_store
            app_instance.state.user_management_store = user_management_store
            app_instance.state.user_store = user_store
            app_instance.state.mcp_token_store = mcp_token_store
            app_instance.state.login_rate_limiter = login_rate_limiter
            app_instance.state.ir_cache = ir_cache
            app_instance.state.compute_executor = compute_executor
            app_instance.state.mcp = mcp
            app_instance.state.embedding_client = embedding_client
            app_instance.state.rate_limiter = rate_limiter
            if getattr(app_instance.state, "agent_service", None) is None:
                app_instance.state.agent_service = live_agent_service
            if getattr(app_instance.state, "agent_conversation_store", None) is None:
                app_instance.state.agent_conversation_store = AgentConversationStore(meta_db)
            if getattr(app_instance.state, "agent_runner", None) is None:
                # Dark until llm_base_url/llm_model are configured; inner calls run as the caller.
                app_instance.state.agent_runner = AgentRunner.from_settings(
                    service=live_agent_service,
                    settings=active_settings,
                    audit_sink=audit_sink,
                    conversation_store=app_instance.state.agent_conversation_store,
                )

            settings_sync = SystemSettingsSync(
                store=system_settings_store,
                env_settings=env_settings,
                listen_dsn=active_settings.meta_db_dsn.get_secret_value(),
                on_update=lambda updated: apply_runtime_settings(
                    app_instance.state, updated
                ),
                initial_version=settings_version,
                poll_interval_sec=active_settings.ir_cache_poll_interval_sec,
            )

            await ensure_bootstrap_admin(user_store, active_settings)
            await audit_sink.start()
            await ir_cache.start()
            if getattr(meta_db, "pool", None) is not None:
                await settings_sync.start()
            async with mcp.session_manager.run():
                yield
        finally:
            teardown_steps = []
            if settings_sync is not None:
                teardown_steps.append(("settings_sync.stop", settings_sync.stop))
            if audit_sink is not None:
                teardown_steps.append(("audit_sink.stop", audit_sink.stop))
            if pool_manager is not None:
                teardown_steps.append(("pool_manager.close_all", pool_manager.close_all))
            if ir_cache is not None:
                teardown_steps.append(("ir_cache.stop", ir_cache.stop))
            teardown_steps.append(("meta_db.close", meta_db.close))
            for step_name, step in teardown_steps:
                try:
                    await step()
                except Exception as exc:  # noqa: BLE001 — teardown must close remaining resources
                    logger.warning(
                        "lifespan_shutdown_error",
                        step=step_name,
                        error_type=type(exc).__name__,
                    )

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
    if agent_runner is not None:
        application.state.agent_runner = agent_runner
    if conversation_store is not None:
        application.state.agent_conversation_store = conversation_store

    cors_origins = list(
        settings.cors_allowed_origins
        if settings is not None
        else resolve_cors_allowed_origins()
    )
    cors_holder: list[_CorsController] = []
    application.state.cors_holder = cors_holder
    application.add_middleware(
        SqlRedactionMiddleware,
        settings=settings,
        rest_only=True,
    )
    application.add_middleware(
        _DynamicCorsMiddleware,
        allow_origins=cors_origins,
        holder=cors_holder,
    )
    application.add_middleware(TraceIdMiddleware)
    application.include_router(build_health_router())
    application.include_router(auth_router)
    application.include_router(agent_router)
    application.include_router(admin_router)
    application.add_route(
        "/mcp",
        _McpRootPathAdapter(mcp_proxy),
        methods=["GET", "POST", "DELETE"],
        include_in_schema=False,
    )
    application.mount("/mcp", mcp_proxy)

    @application.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Expose Prometheus metrics."""
        return metrics_response()

    return application


app = create_app()
