import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings

# API lifespan tasks and request tasks share the loop, but not necessarily context variables.
_engines: dict[asyncio.AbstractEventLoop, AsyncEngine] = {}


@asynccontextmanager
async def database_pool(*, worker: bool = False) -> AsyncIterator[None]:
    settings = get_settings()
    if not settings.database_url:
        yield
        return
    loop = asyncio.get_running_loop()
    engine = create_async_engine(
        settings.database_url,
        pool_size=settings.chat_worker_db_pool_size if worker else settings.chat_api_db_pool_size,
        max_overflow=settings.chat_db_max_overflow,
        pool_timeout=settings.chat_db_pool_timeout_seconds,
        pool_pre_ping=settings.chat_db_pool_pre_ping,
        hide_parameters=True,
        connect_args={"connect_timeout": 2},
    )
    _engines[loop] = engine
    try:
        yield
    finally:
        del _engines[loop]
        await engine.dispose()


@asynccontextmanager
async def database() -> AsyncIterator[AsyncConnection]:
    """Use a process-lifetime pool in API/worker entry points and isolated connections for standalone calls."""
    engine = _engines.get(asyncio.get_running_loop())
    if engine is not None:
        async with engine.begin() as connection:
            yield connection
        return

    settings = get_settings()
    if not settings.database_url:
        raise ConnectionError("database is not configured")
    engine = create_async_engine(
        settings.database_url, poolclass=NullPool, hide_parameters=True, connect_args={"connect_timeout": 2}
    )
    try:
        async with engine.begin() as connection:
            yield connection
    finally:
        await engine.dispose()


async def probe_dependencies() -> bool:
    try:
        async with database() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
