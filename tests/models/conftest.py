import pytest

from tests.factories import Workspace, create_workspace


@pytest.fixture
async def workspace(session) -> Workspace:
    """A committed workspace, so its versions are already fixed."""
    created = await create_workspace(session)
    await session.commit()
    return created
