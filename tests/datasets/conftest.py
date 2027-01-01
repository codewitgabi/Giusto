import pytest

from api.v1.models import Project
from tests.factories import create_project, sign_in_as


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    return created
