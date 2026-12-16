from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

_UNAVAILABLE_SERVICE_MARKERS = (
    "connection refused",
    "could not connect",
    "can't connect",
    "cannot connect",
    "connection timed out",
    "connect timeout",
    "server closed the connection",
    "name or service not known",
    "nodename nor servname",
    "unknown host",
)


def _is_unavailable_service(exc: BaseException) -> bool:
    """Only classify transport-level failures as an unavailable service."""
    message = str(exc).lower()
    return any(marker in message for marker in _UNAVAILABLE_SERVICE_MARKERS)


def _normalized_url(database: IntegrationDatabase) -> str:
    url = database.url
    if database.dialect == "postgresql" and "+" not in url.split(":", 1)[0]:
        return url.replace("postgresql:", "postgresql+psycopg:", 1)
    if database.dialect in {"mysql", "doris"} and "+" not in url.split(":", 1)[0]:
        return url.replace("mysql:", "mysql+asyncmy:", 1)
    return url


@dataclass(frozen=True, slots=True)
class IntegrationDatabase:
    dialect: str
    url: str


@pytest.fixture(params=("postgresql", "mysql", "doris"), ids=("postgresql", "mysql", "doris"))
def integration_database(request: pytest.FixtureRequest) -> IntegrationDatabase:
    """Return an explicitly configured database, or skip this integration case."""
    dialect = str(request.param)
    env_name = f"SL_TEST_{dialect.upper()}_URL"
    url = os.environ.get(env_name)
    if not url:
        pytest.skip(f"{env_name} is not configured; integration service unavailable")
    return IntegrationDatabase(dialect=dialect, url=url)


@pytest.fixture
async def database_connection(
    integration_database: IntegrationDatabase,
) -> AsyncIterator[Any]:
    """Yield a SQLAlchemy async connection and never fall back to a fake adapter."""
    pytest.importorskip(
        "sqlalchemy", reason="SQLAlchemy is required for database integration tests"
    )
    from sqlalchemy.exc import NoSuchModuleError, SQLAlchemyError
    from sqlalchemy.ext.asyncio import create_async_engine

    url = _normalized_url(integration_database)
    try:
        engine = create_async_engine(url, pool_pre_ping=True)
        connection = await engine.connect()
    except (ModuleNotFoundError, NoSuchModuleError) as exc:
        if isinstance(exc, NoSuchModuleError):
            driver_prefix = integration_database.url.split(":", 1)[0]
            if "+" in driver_prefix:
                raise
        if "engine" in locals():
            await engine.dispose()
        pytest.skip(f"optional {integration_database.dialect} driver unavailable")
    except SQLAlchemyError as exc:
        if "engine" in locals():
            await engine.dispose()
        if not _is_unavailable_service(exc):
            raise
        pytest.skip(f"{integration_database.dialect} integration service unavailable")
    try:
        yield connection
    finally:
        await connection.close()
        await engine.dispose()


@pytest.fixture
async def database_engine(integration_database: IntegrationDatabase) -> AsyncIterator[Any]:
    """Provide an engine for cancellation control queries on a separate connection."""
    pytest.importorskip(
        "sqlalchemy", reason="SQLAlchemy is required for database integration tests"
    )
    from sqlalchemy.ext.asyncio import create_async_engine

    url = _normalized_url(integration_database)
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        await engine.dispose()
