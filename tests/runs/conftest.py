import pytest

from api.v1.models import Project, Provider
from api.v1.services.connection import connection_service
from tests.factories import create_project, sign_in_as
from tests.runs.steps import CONNECTION, MODEL, set_price


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in, with a model that has a price."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    await connection_service.save(
        session, created.id, CONNECTION, Provider.OPENAI, key="sk-1"
    )
    await set_price(session, created, MODEL)
    return created
