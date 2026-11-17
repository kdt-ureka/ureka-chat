import os

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from app.config import get_settings
from tests.integration.test_persona_api import api as persona_api

api = persona_api


@pytest.fixture(scope="session", autouse=True)
def isolated_database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")
    parsed = make_url(url)
    if not parsed.database or parsed.database != "ureka_chat_test":
        pytest.fail("Integration tests require an explicit isolated ureka_chat_test database")
    os.environ["DATABASE_URL"] = url
    os.environ["RECOMMEND_COMPLETION_RESERVE_SECONDS"] = "2"
    get_settings.cache_clear()
    # Explicit test database only; never touch the separate local demo database.
    with psycopg.connect(url.replace("postgresql+psycopg:", "postgresql:")) as connection:
        connection.execute("DROP SCHEMA IF EXISTS chat CASCADE")
        connection.execute("DROP TABLE IF EXISTS public.alembic_version")
    command.upgrade(Config("alembic.ini"), "head")
    yield
    get_settings.cache_clear()
