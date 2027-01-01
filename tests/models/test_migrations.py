import asyncio

from alembic import command
from alembic.config import Config as AlembicConfig

from tests.conftest import ROOT_DIR


async def test_the_migrations_match_the_models(app):
    """Fails when a model changed without a migration."""
    await asyncio.to_thread(command.check, AlembicConfig(str(ROOT_DIR / "alembic.ini")))
