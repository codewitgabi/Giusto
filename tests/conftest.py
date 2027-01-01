"""
Fixtures for the integration tests, which run the real app against a real
PostgreSQL database. Only third parties are ever faked.

``TEST_DATABASE_URL`` names the database. Migrations are applied to it once per
run, and every table is emptied before each test.
"""

import asyncio
import os
from pathlib import Path

import pytest_asyncio
from alembic import command
from alembic.config import Config as AlembicConfig
from asgi_lifespan import LifespanManager
from dotenv import dotenv_values
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

ROOT_DIR = Path(__file__).resolve().parent.parent


def _use_test_database() -> None:
    """
    Point the app at the test database. This has to happen before any ``api``
    module is imported, because the config is read at import time.
    """
    url = os.environ.get("TEST_DATABASE_URL") or dotenv_values(ROOT_DIR / ".env").get(
        "TEST_DATABASE_URL"
    )
    if not url:
        raise RuntimeError("Set TEST_DATABASE_URL in .env to run the tests")
    name = make_url(url).database or ""
    if "test" not in name.lower():
        raise RuntimeError(
            f"Refusing to empty {name!r}: a test database has 'test' in its name"
        )
    os.environ["DATABASE_URL"] = url
    os.environ["ENVIRONMENT"] = "test"


_use_test_database()


@pytest_asyncio.fixture(scope="session")
async def app():
    """The migrated, started app, shared by the whole run."""
    # Alembic's env.py starts its own event loop, so it needs its own thread.
    alembic_config = AlembicConfig(str(ROOT_DIR / "alembic.ini"))
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    from main import app as fastapi_app

    # A hosted database can take a while to wake up.
    async with LifespanManager(fastapi_app, startup_timeout=60):
        yield fastapi_app


@pytest_asyncio.fixture(autouse=True)
async def _empty_tables(app):
    from api.database import db
    from api.v1.models import Base

    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    if tables:
        async with db.get_engine().begin() as connection:
            await connection.execute(
                text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE")
            )


@pytest_asyncio.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as http_client:
        yield http_client


@pytest_asyncio.fixture
async def session(app):
    """A session on the app's own engine, for seeding and checking rows."""
    from api.database import db

    async with db.session() as db_session:
        yield db_session
