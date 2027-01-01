"""Checks every route in the contract, including ones added later."""

import json

import pytest

from api.v1.models import RunStatus
from scripts.export_openapi import render_contract
from tests.factories import create_user, create_workspace, sign_in_as

# The only operations that answer someone who isn't signed in.
PUBLIC = {"getHealth", "signUp", "signIn", "signOut"}

OPERATIONS = [
    pytest.param(method.upper(), path, id=operation["operationId"])
    for path, operations in json.loads(render_contract())["paths"].items()
    for method, operation in operations.items()
    if operation["operationId"] not in PUBLIC
]
PROJECT_OPERATIONS = [
    operation for operation in OPERATIONS if "{project_id}" in operation.values[1]
]


@pytest.fixture
async def real_ids(session) -> dict[str, str]:
    """Values for the names in paths. A route with a new name needs one here."""
    workspace = await create_workspace(session)
    # If access were ever allowed, a finished run's stream would end at once.
    workspace.run.status = RunStatus.COMPLETED
    await session.commit()
    return {
        "project_id": str(workspace.project.id),
        "run_id": str(workspace.run.id),
    }


@pytest.mark.parametrize("method, path", OPERATIONS)
async def test_every_other_route_needs_a_signed_in_user(client, real_ids, method, path):
    response = await client.request(method, path.format(**real_ids))

    assert response.status_code == 401
    assert response.json()["error"] == "not_signed_in"


@pytest.mark.parametrize("method, path", PROJECT_OPERATIONS)
async def test_someone_elses_project_looks_missing(
    client, session, real_ids, method, path
):
    stranger = await create_user(session)
    await sign_in_as(client, session, stranger.id)

    response = await client.request(method, path.format(**real_ids))

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"
