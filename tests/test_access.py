"""Checks every route in the contract, including ones added later."""

import json
import uuid
from decimal import Decimal

import pytest

from api.v1.models import Provider, RunStatus, RunVersion
from api.v1.services.api_key import api_key_service
from api.v1.services.connection import connection_service
from api.v1.services.model_price import model_price_service
from api.v1.services.run import RunSetup, run_service
from scripts.export_openapi import render_contract
from tests.factories import (
    NO_ESTIMATE,
    create_project,
    create_user,
    create_workspace,
    sign_in_as,
)

# The only operations that answer someone who isn't signed in.
PUBLIC = {"getHealth", "signUp", "signIn", "signOut"}

# The only operations that accept the project's API key.
FOR_API_KEYS = {
    "editDataset",
    "cancelRun",
    "createPrompt",
    "createRun",
    "createScorer",
    "getProject",
    "getPromptVersion",
    "getRemainingCost",
    "getRun",
    "getScorerVersion",
    "listAnswers",
    "listDatasetVersions",
    "listDatasets",
    "listModels",
    "listPromptVersions",
    "listPrompts",
    "listRuns",
    "listScorerVersions",
    "listScorers",
    "listTestCases",
    "repeatRun",
    "resumeRun",
    "savePromptVersion",
    "saveScorerVersion",
    "startRun",
    "tryScorer",
    "uploadDataset",
    "uploadDatasetVersion",
    "watchRunProgress",
}

PROMPT = {
    "messages": [{"role": "user", "content": "Hi"}],
    "connection": "openai",
    "model": "gpt-6-luna",
}

CONFIG = {"kind": "contains", "text": "sorry"}

# What an operation needs to succeed, besides its path.
REQUESTS = {
    "createPrompt": {"json": {"name": "New", **PROMPT}},
    "savePromptVersion": {"json": {"baseVersion": 1, **PROMPT}},
    "createScorer": {"json": {"name": "New", "config": CONFIG}},
    "saveScorerVersion": {"json": {"baseVersion": 1, "config": CONFIG}},
    "tryScorer": {"json": {"config": CONFIG, "answer": "Hi"}},
    "editDataset": {"json": {"baseVersion": 1, "add": [{"input": {"q": "Hi"}}]}},
    "resumeRun": {"json": {"confirmedCostUsd": "100", "spendingCapUsd": "100"}},
    "startRun": {"json": {"confirmedCostUsd": "100"}},
    "uploadDataset": {"params": {"name": "New", "format": "csv"}, "content": "q\nHi"},
    "uploadDatasetVersion": {"params": {"format": "csv"}, "content": "q\nHi"},
}

# Each operation's name, with its method and path.
OPERATIONS = {
    operation["operationId"]: (method.upper(), path)
    for path, operations in json.loads(render_contract())["paths"].items()
    for method, operation in operations.items()
    if operation["operationId"] not in PUBLIC
}
PROJECT_OPERATIONS = [
    name for name, (_, path) in OPERATIONS.items() if "{project_id}" in path
]


async def _call(client, name: str, ids: dict[str, str], **options):
    method, path = OPERATIONS[name]
    request = dict(REQUESTS.get(name, {}))
    if name == "startRun":
        ids = {**ids, "run_id": ids["pending_run_id"]}
    if name == "cancelRun":
        ids = {**ids, "run_id": ids["running_run_id"]}
    if name == "createRun":
        request["json"] = {
            "datasetVersionId": ids["dataset_version_id"],
            "currentVersionId": ids["prompt_version_id"],
            "newVersionId": ids["prompt_version_id"],
        }
    return await client.request(method, path.format(**ids), **request, **options)


def _authorization(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def real_ids(session) -> dict[str, str]:
    """Values for the names in paths. A route with a new name needs one here."""
    workspace = await create_workspace(session)
    # If access were ever allowed, a finished run's stream would end at once.
    workspace.run.status = RunStatus.COMPLETED
    session.add(
        RunVersion(
            project_id=workspace.project.id,
            run_id=workspace.run.id,
            position=1,
            prompt_version_id=workspace.prompt_version.id,
            **NO_ESTIMATE,
        )
    )
    api_key, _ = await api_key_service.create(session, workspace.project.id, "CI")
    await connection_service.save(
        session, workspace.project.id, "openai", Provider.OPENAI, key="sk-1"
    )
    await model_price_service.save(
        session,
        workspace.project.id,
        "openai",
        workspace.prompt_version.model,
        input_usd_per_million=Decimal(1),
        output_usd_per_million=Decimal(1),
    )
    setup = RunSetup(
        dataset_version_id=workspace.dataset_version.id,
        current_version_id=workspace.prompt_version.id,
        new_version_id=workspace.prompt_version.id,
        repeats=1,
        parallel_calls=1,
        max_average_cost_usd=None,
        max_p95_latency_ms=None,
        spending_cap_usd=None,
    )
    pending, running = [
        await run_service.create(session, workspace.project.id, setup) for _ in range(2)
    ]
    running.run.status = RunStatus.RUNNING
    await session.commit()
    return {
        "pending_run_id": str(pending.run.id),
        "running_run_id": str(running.run.id),
        "api_key_id": str(api_key.id),
        "dataset_id": str(workspace.dataset_version.dataset_id),
        "dataset_version_id": str(workspace.dataset_version.id),
        "name": "openai",
        "number": "1",
        "price_id": str(uuid.uuid4()),
        "project_id": str(workspace.project.id),
        "prompt_id": str(workspace.prompt_version.prompt_id),
        "prompt_version_id": str(workspace.prompt_version.id),
        "run_id": str(workspace.run.id),
        "scorer_id": str(workspace.scorer_version.scorer_id),
    }


@pytest.mark.parametrize("name", OPERATIONS)
async def test_every_other_route_needs_a_signed_in_user(client, real_ids, name):
    response = await _call(client, name, real_ids)

    assert response.status_code == 401
    assert response.json()["error"] == "not_signed_in"


@pytest.mark.parametrize("name", PROJECT_OPERATIONS)
async def test_someone_elses_project_looks_missing(client, session, real_ids, name):
    stranger = await create_user(session)
    await sign_in_as(client, session, stranger.id)

    response = await _call(client, name, real_ids)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


@pytest.mark.parametrize("name", OPERATIONS)
async def test_an_api_key_works_only_where_listed(client, session, real_ids, name):
    project_id = uuid.UUID(real_ids["project_id"])
    _, key = await api_key_service.create(session, project_id, "CI")

    response = await _call(client, name, real_ids, headers=_authorization(key))

    if name in FOR_API_KEYS:
        assert response.is_success
    else:
        assert response.status_code == 401


@pytest.mark.parametrize("name", PROJECT_OPERATIONS)
async def test_an_api_key_cannot_reach_another_project(client, session, real_ids, name):
    other = await create_project(session)
    _, key = await api_key_service.create(session, other.id, "CI")

    response = await _call(client, name, real_ids, headers=_authorization(key))

    assert response.status_code == (404 if name in FOR_API_KEYS else 401)
