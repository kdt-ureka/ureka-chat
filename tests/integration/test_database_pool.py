import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.config import get_settings
from app.repositories.database import database, database_pool
from tests.integration.test_persona_api import api  # noqa: F401


def test_pool_reuses_connection_and_enforces_capacity(api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CHAT_WORKER_DB_POOL_SIZE", "1")
    monkeypatch.setenv("CHAT_DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("CHAT_DB_POOL_TIMEOUT_SECONDS", "0.05")
    get_settings.cache_clear()

    async def check():
        async with database_pool(worker=True):
            async with database() as first:
                backend = await first.scalar(text("SELECT pg_backend_pid()"))
                with pytest.raises(PoolTimeoutError):
                    async with database():
                        pytest.fail("Pool exceeded its connection cap")
            async with database() as reused:
                assert await reused.scalar(text("SELECT pg_backend_pid()")) == backend

    try:
        asyncio.run(check())
    finally:
        get_settings.cache_clear()
