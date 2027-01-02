from collections.abc import AsyncIterator

import httpx2
import pytest

from api.v1.models import Project, Provider
from api.v1.services import run_execution
from api.v1.services.connection import connection_service
from api.v1.services.providers import provider_service
from api.v1.services.providers.service import ProviderService
from tests.factories import create_project, sign_in_as
from tests.runs.execution import Model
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


@pytest.fixture
async def model(monkeypatch) -> AsyncIterator[Model]:
    """The provider's stand-in. No test calls a real one."""
    fake = Model()
    monkeypatch.setattr(
        ProviderService, "_transport", lambda self: httpx2.MockTransport(fake.handle)
    )
    monkeypatch.setattr(run_execution, "RETRY_WAITS_SECONDS", (0.01, 0.02, 0.03))
    await provider_service.close()
    yield fake
    await provider_service.close()
