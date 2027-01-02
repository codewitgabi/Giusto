from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, update

from api.v1.models import Connection, Job, Project, Provider, Run
from api.v1.services.run import run_service
from tests.runs.execution import carry_out, results, set_up, start
from tests.runs.steps import runs_path, set_price

SETUP = (
    "datasetVersionId",
    "repeats",
    "parallelCalls",
    "maxAverageCostUsd",
    "maxP95LatencyMs",
)


async def _repeat(client, project, run, **options):
    return await client.post(runs_path(project, run["id"], "repeat"), **options)


async def test_a_repeated_run_has_the_same_setup_and_gets_new_answers(
    client, session, project, model
):
    run = await set_up(
        client,
        session,
        project,
        repeats=5,
        parallelCalls=7,
        maxAverageCostUsd="0.5",
        maxP95LatencyMs=900,
        spendingCapUsd="3",
    )
    await carry_out(client, session, project, run)
    assert len(model.asked) == 20

    response = await _repeat(client, project, run)
    assert response.status_code == 201, response.text
    again = response.json()["data"]
    assert again["id"] != run["id"]
    assert (again["repeatedFromId"], run["repeatedFromId"]) == (run["id"], None)
    assert (again["status"], again["reuseAnswers"]) == ("pending", False)
    assert {name: again[name] for name in SETUP} == {name: run[name] for name in SETUP}
    for side in ("current", "new"):
        assert again[side]["promptVersionId"] == run[side]["promptVersionId"]
        assert again[side]["estimatedReusedAnswers"] == 0
    assert Decimal(again["spendingCapUsd"]) == 3
    assert "connection_changed" not in again["warnings"]
    # Nothing is asked before someone confirms the cost.
    assert len(model.asked) == 20

    await session.execute(delete(Job))
    await session.commit()
    done = await carry_out(client, session, project, again)
    assert done["status"] == "completed"
    assert len(model.asked) == 40
    assert not any(result.reused for result in await results(session))


async def test_a_repeated_run_can_reuse_answers(client, session, project, model):
    run = await set_up(client, session, project)
    await carry_out(client, session, project, run)
    response = await _repeat(client, project, run, json={"reuseAnswers": True})
    again = response.json()["data"]
    assert again["reuseAnswers"] is True
    assert again["new"]["estimatedReusedAnswers"] == 6
    assert Decimal(again["estimatedCostUsd"]) == 0


async def test_a_default_cap_follows_the_new_cost(client, session, project, model):
    run = await set_up(client, session, project)
    await set_price(session, project, "test-model", output=100)
    again = (await _repeat(client, project, run)).json()["data"]
    assert Decimal(again["estimatedCostUsd"]) > Decimal(run["spendingCapUsd"])
    assert Decimal(again["spendingCapUsd"]) >= 2 * Decimal(again["estimatedCostUsd"])


async def test_it_says_if_a_connection_has_changed(client, session, project, model):
    run = await set_up(client, session, project)
    await session.execute(
        update(Connection).values(
            provider=Provider.CUSTOM,
            base_url="https://models.example.com/v1",
            encrypted_key=None,
        )
    )
    await session.commit()
    again = (await _repeat(client, project, run)).json()["data"]
    assert "connection_changed" in again["warnings"]
    listed = (await client.get(runs_path(project))).json()["data"]["runs"]
    assert ["connection_changed" in found["warnings"] for found in listed] == [
        True,
        False,
    ]
    # A repeat of the new one goes to the same place as that.
    third = (await _repeat(client, project, again)).json()["data"]
    assert "connection_changed" not in third["warnings"]

    # Without the past run, there's nothing to compare with.
    assert (await client.delete(runs_path(project, run["id"]))).status_code == 200
    shown = (await client.get(runs_path(project, again["id"]))).json()["data"]
    assert shown["repeatedFromId"] == run["id"]
    assert "connection_changed" not in shown["warnings"]


@pytest.mark.parametrize("is_repeated", [True, False])
async def test_a_run_doesnt_start_somewhere_else_unseen(
    client, session, project, model, is_repeated
):
    run = await set_up(client, session, project)
    if is_repeated:
        run = (await _repeat(client, project, run)).json()["data"]
    await session.execute(
        update(Connection).values(
            provider=Provider.CUSTOM,
            base_url="https://models.example.com/v1",
            encrypted_key=None,
        )
    )
    await session.commit()

    refused = await start(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (409, "connection_changed")
    assert await session.scalar(select(func.count()).select_from(Job)) == 0
    shown = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert shown["status"] == "pending"
    assert ("connection_changed" in shown["warnings"]) is is_repeated
    assert shown["estimatedCostUsd"] == refused.json()["estimated_cost_usd"]
    # It was shown now.
    assert (await start(client, project, shown)).status_code == 200


async def test_a_run_thats_deleted_while_its_repeated_is_missing(
    client, session, project, model, monkeypatch
):
    run = await set_up(client, session, project)
    find = run_service._find

    async def find_and_lose(*args, **kwargs):
        found = await find(*args, **kwargs)
        await session.execute(delete(Run))
        await session.commit()
        return found

    monkeypatch.setattr(run_service, "_find", find_and_lose)
    refused = await _repeat(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (404, "not_found")


async def test_a_run_that_cant_work_any_more_isnt_repeated(
    client, session, project, model
):
    run = await set_up(client, session, project)
    await session.execute(delete(Connection))
    await session.commit()
    refused = await _repeat(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (422, "invalid_run")
    assert await session.scalar(select(func.count()).select_from(Run)) == 1


@pytest.mark.parametrize("body", [{"reuseAnswer": True}, {"reuseAnswers": None}])
async def test_a_wrong_option_is_refused(client, session, project, model, body):
    run = await set_up(client, session, project)
    assert (await _repeat(client, project, run, json=body)).status_code == 422


async def test_another_projects_run_cannot_be_repeated(client, session, project, model):
    """Even if both have the same owner."""
    other = Project(owner_id=project.owner_id, name="Other")
    session.add(other)
    await session.commit()
    run = await set_up(client, session, project)
    refused = await _repeat(client, other, run)
    assert (refused.status_code, refused.json()["error"]) == (404, "not_found")
