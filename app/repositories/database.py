from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings


@asynccontextmanager
async def database() -> AsyncIterator[AsyncConnection]:
    """트랜잭션 수명과 연결 수명을 함께 제한한다. 프로세스/테스트 간 pool을 공유하지 않는다."""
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
