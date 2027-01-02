"""
Fixtures for the integration tests, which run the real app against real
PostgreSQL and Redis databases. Only third parties are ever faked.

``TEST_DATABASE_URL`` and ``TEST_REDIS_URL`` name the databases. The tables are created
anew once per run, and both databases are emptied before each test.
"""

import asyncio
import base64
import os
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config as AlembicConfig
from asgi_lifespan import LifespanManager
import httpx2
from dotenv import dotenv_values
from httpx import ASGITransport, AsyncClient
from redis.asyncio.connection import parse_url
from sqlalchemy import text
from sqlalchemy.engine import make_url

ROOT_DIR = Path(__file__).resolve().parent.parent

WEB_APP = "http://localhost:3000"


def redis_database(url: str) -> tuple[str, int, int]:
    """Return what a Redis URL points at, however its address is written."""
    parts = parse_url(url)
    host = parts.get("host", "localhost")
    if host in ("localhost", "::1"):
        host = "127.0.0.1"
    return host, parts.get("port", 6379), parts.get("db", 0)


def _use_test_databases() -> None:
    """
    Point the app at the test databases. This has to happen before any ``api``
    module is imported, because the config is read at import time.
    """
    settings = {**dotenv_values(ROOT_DIR / ".env"), **os.environ}
    url = settings.get("TEST_DATABASE_URL")
    redis_url = settings.get("TEST_REDIS_URL")
    if not url or not redis_url:
        raise RuntimeError(
            "Set TEST_DATABASE_URL and TEST_REDIS_URL in .env to run the tests"
        )
    development_url = settings.get("REDIS_URL") or "redis://127.0.0.1:6379/0"
    if redis_database(redis_url) == redis_database(development_url):
        raise RuntimeError("Refusing to empty REDIS_URL: TEST_REDIS_URL must differ")
    name = make_url(url).database or ""
    if "test" not in name.lower():
        raise RuntimeError(
            f"Refusing to empty {name!r}: a test database has 'test' in its name"
        )
    os.environ["DATABASE_URL"] = url
    os.environ["REDIS_URL"] = redis_url
    os.environ["ENVIRONMENT"] = "test"
    os.environ["ALLOW_SIGN_UP"] = "false"
    os.environ["ALLOW_PRIVATE_ADDRESSES"] = "false"
    os.environ["ENCRYPTION_KEYS"] = base64.b64encode(bytes(32)).decode()
    os.environ["SESSION_COOKIE_SECURE"] = "true"
    os.environ["ALLOWED_ORIGINS"] = WEB_APP


_use_test_databases()


async def _drop_tables() -> None:
    """
    Remove everything from the test database. Otherwise a migration that was edited
    after an earlier run would count as applied, and its changes would be missing.
    """
    from api.database import db

    await db.connect()
    try:
        async with db.get_engine().begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    finally:
        await db.disconnect()


@pytest_asyncio.fixture(scope="session")
async def app():
    """The migrated, started app, shared by the whole run."""
    await _drop_tables()
    # Alembic's env.py starts its own event loop, so it needs its own thread.
    alembic_config = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    from main import app as fastapi_app

    # A hosted database can take a while to wake up.
    async with LifespanManager(fastapi_app, startup_timeout=60):
        yield fastapi_app


@pytest_asyncio.fixture(autouse=True)
async def _empty_databases(app):
    from api.database import db
    from api.redis import redis_db
    from api.v1.models import Base

    await redis_db.client.flushdb()
    # Deleting the projects deletes the rows they own, and is far quicker than
    # truncating every table.
    async with db.get_engine().begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            if "project_id" not in table.c:
                await connection.execute(table.delete())


@pytest.fixture(autouse=True)
def provider_replies(monkeypatch) -> dict[str, httpx2.Response]:
    """
    Stands in for every model provider, so no test ever calls a real one. Set a
    reply by host. Without one, the provider accepts the key.
    """
    from api.v1.services.providers.service import ProviderService

    replies = {}

    def reply(request: httpx2.Request) -> httpx2.Response:
        return replies.get(request.url.host) or httpx2.Response(200, json={})

    for name in ("_transport", "_custom_transport"):
        monkeypatch.setattr(
            ProviderService, name, lambda self: httpx2.MockTransport(reply)
        )
    return replies


@pytest_asyncio.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        # HTTPS, or the session cookie wouldn't be sent back.
        base_url="https://testserver",
        headers={"Origin": WEB_APP},
    ) as http_client:
        yield http_client


@pytest_asyncio.fixture
async def session(app):
    """A session on the app's own engine, for seeding and checking rows."""
    from api.database import db

    async with db.session() as db_session:
        yield db_session
