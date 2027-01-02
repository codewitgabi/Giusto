import asyncio
from collections import Counter
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, insert, select, update

from api.database import db
from api.v1.models import (
    Connection,
    Job,
    JobStatus,
    ModelPrice,
    Project,
    Provider,
    Run,
    RunStatus,
)
from api.v1.services import run_execution
from api.v1.services.connection import connection_service
from api.v1.services.jobs import job_service
from api.v1.services.run_execution import run_execution_service
from tests.providers.replies import openai_reply
from tests.runs.execution import (
    ANSWER_COST,
    carry_out,
    do_job,
    fail,
    results,
    set_up,
    start,
)
from tests.runs.steps import runs_path, set_price


async def _cancel(client, project, run):
    return await client.post(runs_path(project, run["id"], "cancel"))


async def _remaining(client, project, run):
    return await client.get(runs_path(project, run["id"], "remaining"))


async def _resume(client, project, run, cost="100", **body):
    return await client.post(
        runs_path(project, run["id"], "resume"),
        json={"confirmedCostUsd": cost, **body},
    )


async def _cancel_midway(client, session, project, model, run, after=5) -> dict:
    """Start a run, cancel it after some calls, and return it once it has ended."""
    release = asyncio.Event()

    async def reply():
        if len(model.asked) > after:
            await release.wait()
        return openai_reply()

    model.reply = lambda prompt, before: reply()
    await start(client, project, run)
    task = asyncio.create_task(_work())
    async with asyncio.timeout(20):
        while len(model.asked) <= after:
            await asyncio.sleep(0.01)
    cancelled = await _cancel(client, project, run)
    assert cancelled.status_code == 200
    data = cancelled.json()["data"]
    # The calls underway still have to be saved.
    assert (data["status"], data["cancelling"]) == ("running", True)
    assert (await _resume(client, project, run)).json()["error"] == "run_is_running"
    release.set()
    await asyncio.wait_for(task, 20)
    model.reply = lambda prompt, before: openai_reply()
    return (await client.get(runs_path(project, run["id"]))).json()["data"]


async def _work() -> None:
    """Do the one waiting job, as a worker does."""
    async with db.session() as session:
        job_id = await session.scalar(select(Job.id))
    job = await job_service.claim(job_id, "worker")
    await job_service.run(job)
    await job_service.complete(job)


async def test_cancelling_saves_the_calls_underway_and_starts_no_more(
    client, session, project, model
):
    run = await set_up(client, session, project, cases=10, parallelCalls=4)
    ended = await _cancel_midway(client, session, project, model, run)
    assert (ended["status"], ended["cancelling"]) == ("cancelled", False)
    assert ended["stopReason"] is None and ended["finishedAt"]
    assert len(model.asked) < 15
    assert len(await results(session)) == len(model.asked)
    assert Decimal(ended["actualCostUsd"]) == len(model.asked) * ANSWER_COST
    # Cancelling it twice is harmless.
    assert (await _cancel(client, project, run)).status_code == 200


async def test_resuming_asks_only_for_what_is_missing(client, session, project, model):
    run = await set_up(client, session, project, cases=10, parallelCalls=4)
    await _cancel_midway(client, session, project, model, run)
    missing = 60 - len(model.asked)

    rest = (await _remaining(client, project, run)).json()["data"]
    assert rest["answers"] == missing
    # Answers have 50 tokens at $10 a million, rather than the guess of 1,000.
    expected = Decimal(rest["estimatedCostUsd"])
    assert missing * Decimal("0.0005") < expected < missing * Decimal("0.0006")

    resumed = await _resume(client, project, run, rest["estimatedCostUsd"])
    assert resumed.status_code == 200, resumed.text
    data = resumed.json()["data"]
    assert (data["status"], data["finishedAt"]) == ("running", None)
    assert data["estimatedCostUsd"] == run["estimatedCostUsd"]
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert Counter(model.asked) == {
        f"{side} {n}": 3 for side in ("current", "new") for n in range(10)
    }
    assert Decimal(done["actualCostUsd"]) == 60 * ANSWER_COST
    refused = await _resume(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (409, "nothing_to_resume")


async def test_a_run_that_no_worker_has_is_cancelled_at_once(
    client, session, project, model
):
    run = await set_up(client, session, project)
    refused = await _cancel(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (409, "run_not_running")
    await start(client, project, run)
    data = (await _cancel(client, project, run)).json()["data"]
    assert (data["status"], data["cancelling"]) == ("cancelled", False)
    assert await session.scalar(select(func.count()).select_from(Job)) == 0


async def test_a_cancelled_run_ends_if_its_worker_is_gone(
    client, session, project, model
):
    runs = [await set_up(client, session, project) for _ in range(2)]
    for run in runs:
        await start(client, project, run)
    await session.execute(update(Job).values(status=JobStatus.RUNNING))
    await session.commit()
    for run in runs:
        assert (await _cancel(client, project, run)).json()["data"]["cancelling"]
    await run_execution_service.end_abandoned()
    assert set(await session.scalars(select(Run.status))) == {RunStatus.RUNNING}

    # Its job waits to be tried again, or has given up.
    for run, status in zip(runs, (JobStatus.QUEUED, JobStatus.FAILED), strict=True):
        await session.execute(
            update(Job)
            .where(Job.payload["run_id"].astext == run["id"])
            .values(status=status)
        )
    await session.commit()
    await run_execution_service.end_abandoned()
    rows = (
        await session.execute(select(Run.status, Run.is_cancelling, Run.stop_reason))
    ).all()
    assert [tuple(row) for row in rows] == [(RunStatus.CANCELLED, False, None)] * 2


async def test_cancelling_after_the_last_call_started_still_completes(
    client, session, project, model
):
    run = await set_up(client, session, project, cases=1, repeats=1)
    ended = await _cancel_midway(client, session, project, model, run, after=1)
    assert (ended["status"], ended["cancelling"]) == ("completed", False)


async def test_failed_answers_are_asked_for_again(client, session, project, model):
    model.reply = lambda prompt, before: (
        fail(400) if prompt == "new 1" else openai_reply()
    )
    run = await set_up(client, session, project)
    done = await carry_out(client, session, project, run)
    assert done["status"] == "completed"

    model.reply = lambda prompt, before: openai_reply()
    rest = (await _remaining(client, project, run)).json()["data"]
    assert rest["answers"] == 3
    await session.execute(delete(Job))
    await session.commit()
    assert (await _resume(client, project, run)).status_code == 200
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert Counter(model.asked)["new 1"] == 6
    assert len(model.asked) == 15
    assert not [result for result in await results(session) if result.error]


async def test_a_capped_run_needs_a_higher_cap(client, session, project, model):
    run = await set_up(client, session, project, cases=4, spendingCapUsd="0.01")
    done = await carry_out(client, session, project, run)
    assert done["stopReason"] == "spending_cap_reached"
    await session.execute(delete(Job))
    await session.commit()

    rest = (await _remaining(client, project, run)).json()["data"]
    assert Decimal(rest["spendingCapUsd"]) == Decimal("0.01")
    refused = await _resume(client, project, run)
    assert refused.status_code == 409
    assert refused.json()["error"] == "spending_cap_too_low"
    assert Decimal(refused.json()["lowest_cap_usd"]) == Decimal(rest["lowestCapUsd"])
    refused = await _resume(client, project, run, spendingCapUsd="0.001")
    assert refused.json()["error"] == "spending_cap_too_low"

    resumed = await _resume(client, project, run, spendingCapUsd="1")
    assert resumed.status_code == 200, resumed.text
    assert Decimal(resumed.json()["data"]["spendingCapUsd"]) == 1
    done = await do_job(client, session, project, run)
    assert (done["status"], done["stopReason"]) == ("completed", None)
    assert len(await results(session)) == 24


async def test_a_default_cap_makes_room_for_the_rest(client, session, project, model):
    run = await set_up(client, session, project)
    await start(client, project, run)
    await _cancel(client, project, run)
    await set_price(session, project, "test-model", output=100)
    rest = (await _remaining(client, project, run)).json()["data"]
    assert Decimal(rest["spendingCapUsd"]) >= 2 * Decimal(rest["estimatedCostUsd"])

    refused = await _resume(client, project, run, run["estimatedCostUsd"])
    assert refused.status_code == 409
    body = refused.json()
    assert body["error"] == "estimate_changed"
    assert body["estimated_cost_usd"] == rest["estimatedCostUsd"]
    assert body["spending_cap_usd"] == rest["spendingCapUsd"]

    resumed = await _resume(client, project, run, rest["estimatedCostUsd"])
    data = resumed.json()["data"]
    assert data["spendingCapUsd"] == rest["spendingCapUsd"]
    # Nothing was answered yet, so the whole run is now expected to cost this.
    assert data["estimatedCostUsd"] == rest["estimatedCostUsd"]


async def test_a_run_that_compares_a_prompt_with_itself_counts_each_side(
    client, session, project, model
):
    run = await set_up(client, session, project, same=True, parallelCalls=1)
    await _cancel_midway(client, session, project, model, run, after=4)
    # Of the first case, the current version has all three, and the new one two.
    rest = (await _remaining(client, project, run)).json()["data"]
    assert rest["answers"] == 7
    await _resume(client, project, run)
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert len(model.asked) == 12


async def test_a_run_resumes_only_where_it_was(client, session, project, model):
    run = await set_up(client, session, project)
    for answer in (
        await _remaining(client, project, run),
        await _resume(client, project, run),
    ):
        assert (answer.status_code, answer.json()["error"]) == (409, "run_not_started")
    await start(client, project, run)
    await _cancel(client, project, run)
    await session.execute(
        update(Connection).values(
            provider=Provider.CUSTOM,
            base_url="https://models.example.com/v1",
            encrypted_key=None,
        )
    )
    await session.commit()
    for answer in (
        await _remaining(client, project, run),
        await _resume(client, project, run),
    ):
        assert answer.status_code == 409
        assert answer.json()["error"] == "connection_changed"

    # Also if the project's price went with the old address.
    await session.execute(delete(ModelPrice))
    await session.commit()
    refused = await _remaining(client, project, run)
    assert refused.json()["error"] == "connection_changed"

    await session.execute(delete(Connection))
    await session.commit()
    refused = await _resume(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (422, "invalid_run")


@pytest.mark.parametrize("has_noticed", [True, False])
async def test_a_worker_that_lost_a_run_leaves_the_resumed_one_alone(
    client, session, project, model, monkeypatch, has_noticed
):
    """It couldn't be reached for a while, so the run was ended without it."""
    monkeypatch.setattr(run_execution, "CHECK_SECONDS", 0.05 if has_noticed else 60)
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return openai_reply()

    model.reply = lambda prompt, before: slow()
    run = await set_up(client, session, project, cases=10, parallelCalls=4)
    await start(client, project, run)
    lost = asyncio.create_task(_work())
    async with asyncio.timeout(20):
        while len(model.asked) < 4:
            await asyncio.sleep(0.01)
    await _cancel(client, project, run)
    await asyncio.sleep(0.5)
    await session.execute(update(Job).values(status=JobStatus.FAILED))
    await session.commit()
    await run_execution_service.end_abandoned()
    assert (await _resume(client, project, run)).status_code == 200

    release.set()
    await asyncio.wait_for(lost, 20)
    shown = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert (shown["status"], shown["finishedAt"]) == ("running", None)
    # It asked for nothing else, and what it had asked for is paid for and saved.
    assert len(model.asked) == len(await results(session)) == 4
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert len(model.asked) == 60
    assert Decimal(done["actualCostUsd"]) == 60 * ANSWER_COST


async def test_a_resumed_run_expects_the_new_price(client, session, project, model):
    """The old one would stop it at a cap that leaves enough room."""
    run = await set_up(client, session, project, cases=10, spendingCapUsd="0.03")
    done = await carry_out(client, session, project, run)
    assert done["stopReason"] == "spending_cap_reached"
    assert len(model.asked) == 50
    await session.execute(delete(Job))
    await session.commit()
    await set_price(session, project, "test-model", input=Decimal("0.1"), output=1)

    resumed = await _resume(client, project, run, spendingCapUsd="0.0307")
    assert resumed.status_code == 200, resumed.text
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert Decimal(done["actualCostUsd"]) == Decimal("0.0306")


async def test_a_run_with_every_answer_needs_no_higher_cap(
    client, session, project, model
):
    """Its worker died before it could mark the run as completed."""
    run = await set_up(client, session, project)
    await carry_out(client, session, project, run)
    await session.execute(delete(Job))
    await session.execute(
        update(Run).values(
            status=RunStatus.FAILED,
            spending_cap_usd=Decimal("0.001"),
            has_default_cap=False,
        )
    )
    await session.commit()
    assert (await _remaining(client, project, run)).json()["data"]["answers"] == 0
    assert (await _resume(client, project, run, "0")).status_code == 200
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert len(model.asked) == 12


async def test_a_version_with_every_answer_needs_no_connection(
    client, session, project, model
):
    await connection_service.save(
        session, project.id, "other", Provider.OPENAI, key="sk-2"
    )
    await session.execute(
        insert(ModelPrice).from_select(
            ["id", "project_id", "connection_id", "model"]
            + ["input_usd_per_million", "output_usd_per_million"],
            select(
                func.gen_random_uuid(),
                ModelPrice.project_id,
                select(Connection.id)
                .where(Connection.name == "other")
                .scalar_subquery(),
                ModelPrice.model,
                ModelPrice.input_usd_per_million,
                ModelPrice.output_usd_per_million,
            ),
        )
    )
    await session.commit()
    model.reply = lambda prompt, before: (
        fail(400) if prompt == "new 1" else openai_reply()
    )
    run = await set_up(client, session, project, current_changes={"provider": "other"})
    await carry_out(client, session, project, run)
    await session.execute(delete(Job))
    await session.execute(delete(Connection).where(Connection.name == "other"))
    await session.commit()
    model.reply = lambda prompt, before: openai_reply()

    rest = (await _remaining(client, project, run)).json()["data"]
    assert rest["answers"] == 3
    resumed = await _resume(client, project, run)
    assert resumed.status_code == 200, resumed.text
    done = await do_job(client, session, project, run)
    assert (done["status"], done["stopReason"]) == ("completed", None)
    assert not [result for result in await results(session) if result.error]


async def test_a_run_is_resumed_only_once(client, session, project, model):
    run = await set_up(client, session, project)
    await start(client, project, run)
    await _cancel(client, project, run)
    # A job that outlived the run, as its worker died after ending it.
    left = job_service.enqueue(
        session,
        project_id=project.id,
        kind="runs.answer",
        payload={"run_id": run["id"]},
    )
    await session.execute(update(Run).values(job_id=left.id))
    await session.commit()
    answers = await asyncio.gather(*[_resume(client, project, run) for _ in range(4)])
    assert sorted(answer.status_code for answer in answers) == [200, 409, 409, 409]
    assert await session.scalar(select(func.count()).select_from(Job)) == 1


async def test_another_projects_run_cannot_be_reached(client, session, project, model):
    """Even if both have the same owner."""
    other_project = Project(owner_id=project.owner_id, name="Other")
    session.add(other_project)
    await session.commit()
    run = await set_up(client, session, project)
    await start(client, project, run)
    for answer in (
        await _cancel(client, other_project, run),
        await _remaining(client, other_project, run),
        await _resume(client, other_project, run),
    ):
        assert (answer.status_code, answer.json()["error"]) == (404, "not_found")
    assert await session.scalar(select(Run.status)) is RunStatus.RUNNING
