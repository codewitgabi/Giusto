import asyncio
import json
import os
import subprocess
import sys
import uuid
from collections import Counter
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import delete, func, select, update

from api.v1.models import (
    Connection,
    Job,
    JobStatus,
    ModelPrice,
    Project,
    Result,
    Run,
    RunStatus,
    RunVersion,
    TestCase,
)
from api.v1.services import run_execution
from api.v1.services.jobs import job_service
from api.v1.services.providers import provider_service
from api.v1.services.providers.service import ProviderService
from api.v1.services.run_execution import run_execution_service
from tests.conftest import ROOT_DIR
from tests.factories import create_workspace
from tests.providers.replies import openai_reply
from tests.runs.steps import (
    create_dataset,
    create_prompt,
    runs_path,
    set_price,
    set_up_run,
)
from worker import Worker

# What an answer of ``openai_reply()`` costs: 100 tokens at $1 and 50 at $10 a million.
ANSWER_COST = Decimal("0.0006")


class Model:
    """Stands in for the provider, and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.most_at_once = 0
        self._at_once = 0
        # Tests replace this. It gets the prompt, and how often it was asked before.
        self.reply = lambda prompt, before: openai_reply()

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        prompt = json.loads(request.content)["input"][0]["content"]
        if not isinstance(prompt, str):
            prompt = prompt[0]["text"]
        before = self.asked.count(prompt)
        self.asked.append(prompt)
        self._at_once += 1
        self.most_at_once = max(self.most_at_once, self._at_once)
        try:
            await asyncio.sleep(0.01)
            reply = self.reply(prompt, before)
            if asyncio.iscoroutine(reply):
                reply = await reply
        finally:
            self._at_once -= 1
        if isinstance(reply, httpx2.Response):
            return reply
        return httpx2.Response(200, json=reply)


def _fail(status: int, code: str | None = None, **headers: str) -> httpx2.Response:
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    body = {"error": {"message": "No", "code": code}}
    return httpx2.Response(status, json=body, headers=names)


@pytest.fixture
async def model(monkeypatch):
    fake = Model()
    monkeypatch.setattr(
        ProviderService, "_transport", lambda self: httpx2.MockTransport(fake.handle)
    )
    monkeypatch.setattr(run_execution, "RETRY_WAITS_SECONDS", (0.01, 0.02, 0.03))
    await provider_service.close()
    yield fake
    await provider_service.close()


async def _set_up(client, session, project, *, cases=2, new="new {{q}}", **changes):
    dataset_id = await create_dataset(
        session, project, [{"q": str(n)} for n in range(cases)]
    )
    current = await create_prompt(session, project, "current {{q}}")
    response = await set_up_run(
        client,
        project,
        dataset_id,
        current,
        await create_prompt(session, project, new),
        **changes,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _start(client, project, run, cost=None):
    return await client.post(
        runs_path(project, run["id"], "start"),
        json={"confirmedCostUsd": cost or run["estimatedCostUsd"]},
    )


async def _carry_out(client, session, project, run) -> dict:
    """Start a run, do its job as a worker would, and return the run."""
    started = await _start(client, project, run)
    assert started.status_code == 200, started.text
    assert started.json()["data"]["status"] == "running"
    return await _do_job(client, session, project, run)


async def _do_job(client, session, project, run) -> dict:
    job = await session.scalar(select(Job))
    await session.commit()
    async with asyncio.timeout(30):
        await job_service.run(job)
    return (await client.get(runs_path(project, run["id"]))).json()["data"]


async def _results(session) -> list[Result]:
    fresh = {"populate_existing": True}
    found = list(await session.scalars(select(Result), execution_options=fresh))
    await session.commit()
    return found


async def test_a_run_gets_every_answer(client, session, project, model):
    run = await _set_up(client, session, project, cases=3)
    done = await _carry_out(client, session, project, run)

    assert (done["status"], done["stopReason"]) == ("completed", None)
    assert done["startedAt"] and done["finishedAt"]
    assert Decimal(done["actualCostUsd"]) == 18 * ANSWER_COST
    assert Counter(model.asked) == {
        f"{side} {n}": 3 for side in ("current", "new") for n in range(3)
    }

    path = runs_path(project, run["id"], "answers")
    first = (await client.get(path, params={"limit": 2})).json()["data"]
    assert [case["position"] for case in first["cases"]] == [0, 1]
    assert first["nextStart"] == 2
    case = first["cases"][1]
    assert case["input"] == {"q": "1"}
    assert [answer["repeat"] for answer in case["current"]] == [0, 1, 2]
    answer = case["new"][0]
    assert (answer["answer"], answer["stopReason"]) == ("hi", "finished")
    assert (answer["model"], answer["error"]) == ("exact-version", None)
    assert (answer["inputTokens"], answer["outputTokens"]) == (100, 50)
    assert Decimal(answer["costUsd"]) == ANSWER_COST
    assert answer["latencyMs"] >= 0
    last = (await client.get(path, params={"start": 2})).json()["data"]
    assert (len(last["cases"]), last["nextStart"]) == (1, None)


async def test_both_versions_answer_a_case_together(client, session, project, model):
    run = await _set_up(client, session, project, repeats=1, parallelCalls=1)
    await _carry_out(client, session, project, run)
    assert model.asked == ["current 0", "new 0", "current 1", "new 1"]
    assert model.most_at_once == 1


async def test_calls_are_made_together_up_to_the_limit(client, session, project, model):
    async def slow():
        await asyncio.sleep(0.3)
        return openai_reply()

    model.reply = lambda prompt, before: slow()
    run = await _set_up(client, session, project, cases=10, parallelCalls=7)
    await _carry_out(client, session, project, run)
    assert model.most_at_once == 7


async def test_a_higher_cost_has_to_be_confirmed_again(client, session, project, model):
    run = await _set_up(client, session, project)
    await set_price(session, project, "test-model", output=20)
    refused = await _start(client, project, run)
    assert refused.status_code == 409
    body = refused.json()
    assert body["error"] == "estimate_changed"
    shown = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert shown["status"] == "pending"
    assert shown["estimatedCostUsd"] == body["estimated_cost_usd"]
    assert await session.scalar(select(func.count()).select_from(Job)) == 0

    # No one chose the cap, so it follows. Otherwise the run would stop halfway.
    assert Decimal(shown["spendingCapUsd"]) >= 2 * Decimal(shown["estimatedCostUsd"])
    assert shown["spendingCapUsd"] == body["spending_cap_usd"]

    # A lower one doesn't.
    await session.commit()
    await set_price(session, project, "test-model", output=1)
    assert (await _start(client, project, shown)).status_code == 200


async def test_a_chosen_cap_stays_when_the_cost_rises(client, session, project, model):
    run = await _set_up(client, session, project, spendingCapUsd="0.2")
    await set_price(session, project, "test-model", output=20)
    assert (await _start(client, project, run)).status_code == 409
    shown = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert Decimal(shown["spendingCapUsd"]) == Decimal("0.2")


async def test_a_run_starts_only_once(client, session, project, model):
    run = await _set_up(client, session, project)
    answers = await asyncio.gather(*[_start(client, project, run) for _ in range(4)])
    assert sorted(answer.status_code for answer in answers) == [200, 409, 409, 409]
    refused = next(answer for answer in answers if answer.status_code == 409)
    assert refused.json()["error"] == "run_already_started"
    assert await session.scalar(select(func.count()).select_from(Job)) == 1


async def test_a_run_that_cant_work_any_more_doesnt_start(
    client, session, project, model
):
    run = await _set_up(client, session, project)
    await session.execute(delete(Connection))
    await session.commit()
    refused = await _start(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (422, "invalid_run")


async def test_temporary_errors_are_tried_again(client, session, project, model):
    model.reply = lambda prompt, before: openai_reply() if before >= 3 else _fail(503)
    run = await _set_up(client, session, project, cases=1, repeats=1)
    done = await _carry_out(client, session, project, run)
    assert done["status"] == "completed"
    assert Counter(model.asked) == {"current 0": 4, "new 0": 4}
    assert all(result.answer == "hi" for result in await _results(session))


async def test_a_call_that_keeps_failing_is_saved_as_an_error(
    client, session, project, model
):
    def reply(prompt, before):
        if prompt == "current 0":
            return _fail(503)
        return _fail(400) if prompt == "new 1" else openai_reply()

    model.reply = reply
    run = await _set_up(client, session, project, repeats=1)
    done = await _carry_out(client, session, project, run)
    assert (done["status"], done["stopReason"]) == ("completed", None)
    # The first is tried four times, and trying the second again can't help.
    assert model.asked.count("current 0") == 4
    assert model.asked.count("new 1") == 1
    errors = sorted(r.error for r in await _results(session) if r.error)
    assert errors == ["rejected", "unavailable"]


@pytest.mark.parametrize(
    "status, code, reason",
    [
        (401, "invalid_api_key", "key_refused"),
        (429, "insufficient_quota", "out_of_credit"),
        (404, "model_not_found", "model_not_found"),
    ],
)
async def test_an_error_that_affects_every_call_stops_the_run(
    client, session, project, model, status, code, reason
):
    model.reply = lambda prompt, before: _fail(status, code)
    run = await _set_up(client, session, project, cases=10, parallelCalls=2)
    done = await _carry_out(client, session, project, run)
    assert (done["status"], done["stopReason"]) == ("failed", reason)
    assert len(model.asked) <= 2
    # The answers are still missing, so that the run can go on later.
    assert await _results(session) == []


async def test_many_failures_in_a_row_stop_the_run(client, session, project, model):
    model.reply = lambda prompt, before: _fail(400)
    run = await _set_up(client, session, project, cases=10, parallelCalls=3)
    done = await _carry_out(client, session, project, run)
    assert (done["status"], done["stopReason"]) == ("failed", "too_many_failures")
    assert 20 <= len(await _results(session)) <= 22


async def test_a_provider_that_takes_few_calls_still_gives_every_answer(
    client, session, project, model
):
    def reply(prompt, before):
        return openai_reply() if model._at_once <= 3 else _fail(429, retry_after="0.05")

    model.reply = reply
    run = await _set_up(client, session, project, cases=20, parallelCalls=50)
    done = await _carry_out(client, session, project, run)
    assert done["status"] == "completed"
    assert not [result for result in await _results(session) if result.error]


async def test_a_provider_that_takes_no_calls_isnt_asked_for_ever(
    client, session, project, model
):
    model.reply = lambda prompt, before: _fail(429)
    run = await _set_up(client, session, project, cases=2, repeats=1)
    done = await _carry_out(client, session, project, run)
    assert done["status"] == "completed"
    assert {result.error for result in await _results(session)} == {"rate_limited"}
    assert len(model.asked) < 40


async def test_a_provider_can_say_how_long_to_wait(client, session, project, model):
    asked_at = []

    def reply(prompt, before):
        asked_at.append(asyncio.get_running_loop().time())
        return _fail(429, retry_after="1") if len(asked_at) == 1 else openai_reply()

    model.reply = reply
    run = await _set_up(client, session, project, parallelCalls=1, repeats=1)
    await _carry_out(client, session, project, run)
    assert asked_at[1] - asked_at[0] >= 1


@pytest.mark.parametrize("parallel_calls", [1, 20])
async def test_the_spending_cap_is_kept(
    client, session, project, model, parallel_calls
):
    run = await _set_up(
        client,
        session,
        project,
        cases=20,
        parallelCalls=parallel_calls,
        spendingCapUsd="0.021",
    )
    done = await _carry_out(client, session, project, run)
    assert (done["status"], done["stopReason"]) == ("failed", "spending_cap_reached")
    # It gets as close as another answer would allow.
    assert Decimal(done["actualCostUsd"]) == 35 * ANSWER_COST
    assert len(await _results(session)) == 35


async def test_an_unreported_length_counts_towards_the_cap(
    client, session, project, model
):
    model.reply = lambda prompt, before: openai_reply(usage=None)
    run = await _set_up(
        client, session, project, cases=5, parallelCalls=1, spendingCapUsd="0.05"
    )
    done = await _carry_out(client, session, project, run)
    assert done["stopReason"] == "spending_cap_reached"
    assert Decimal(done["actualCostUsd"]) == 0
    # Unlike the cost, this says that something was paid.
    assert Decimal("0.04") < Decimal(done["unreportedCostUsd"]) <= Decimal("0.05")
    results = await _results(session)
    # Each was expected to cost a little over a cent.
    assert len(results) == 4
    assert {result.cost_usd for result in results} == {None}


async def test_a_free_model_has_a_known_cost(client, session, project, model):
    await set_price(session, project, "test-model", 0, 0)
    model.reply = lambda prompt, before: openai_reply(usage=None)
    run = await _set_up(client, session, project)
    done = await _carry_out(client, session, project, run)
    assert done["status"] == "completed"
    assert {result.cost_usd for result in await _results(session)} == {Decimal(0)}


async def test_a_run_goes_on_from_what_is_saved(client, session, project, model):
    run = await _set_up(client, session, project)
    await _start(client, project, run)
    sides = (await session.scalars(select(RunVersion))).all()
    case = await session.scalar(select(TestCase).where(TestCase.position == 0))
    for side in sides:
        for repeat in (0, 2):
            session.add(
                Result(
                    project_id=project.id,
                    run_id=side.run_id,
                    run_version_id=side.id,
                    dataset_version_id=case.dataset_version_id,
                    test_case_id=case.id,
                    repeat=repeat,
                    answer="Saved before",
                )
            )
    await session.commit()
    done = await _do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert Counter(model.asked) == {
        "current 0": 1,
        "new 0": 1,
        "current 1": 3,
        "new 1": 3,
    }
    # The job can run again without asking for anything.
    asked = len(model.asked)
    await _do_job(client, session, project, run)
    assert len(model.asked) == asked


@pytest.mark.parametrize(
    "change, reason",
    [
        (delete(Connection), "connection_changed"),
        (
            update(Connection).values(
                provider="custom",
                base_url="https://models.example.com/v1",
                encrypted_key=None,
            ),
            "connection_changed",
        ),
        (update(Connection).values(encrypted_key=bytes(60)), "key_unreadable"),
        (delete(ModelPrice), "price_missing"),
        (delete(Project), None),
    ],
)
async def test_a_run_notices_changes_as_it_goes(
    client, session, project, model, monkeypatch, change, reason
):
    monkeypatch.setattr(run_execution, "CHECK_SECONDS", 0)
    run = await _set_up(client, session, project, cases=10, parallelCalls=1)

    async def reply():
        if len(model.asked) == 3:
            await session.execute(change)
            await session.commit()
        return openai_reply()

    model.reply = lambda prompt, before: reply()
    await _start(client, project, run)
    job = await session.scalar(select(Job))
    await session.commit()
    async with asyncio.timeout(20):
        await job_service.run(job)
    assert len(model.asked) == 3
    row = await session.scalar(select(Run).execution_options(populate_existing=True))
    if reason is None:
        assert row is None
        return
    assert (row.status, row.stop_reason) == (RunStatus.FAILED, reason)
    # The answer that was underway is paid for, so it's kept.
    assert len(await _results(session)) == 3


async def test_what_the_database_cant_hold_is_replaced(client, session, project, model):
    def reply(prompt, before):
        answer = openai_reply()
        answer["output"][0]["content"][0]["text"] = "a\0b\ud800"
        answer["usage"]["output_tokens"] = 10**12
        return httpx2.Response(
            200,
            content=json.dumps(answer).encode(),
            headers={"Content-Type": "application/json"},
        )

    model.reply = reply
    run = await _set_up(client, session, project, cases=1, repeats=1)
    done = await _carry_out(client, session, project, run)
    assert done["status"] == "completed"
    for result in await _results(session):
        assert result.answer.startswith("a\ufffdb")
        assert (result.output_tokens, result.cost_usd) == (None, None)


async def test_a_short_database_problem_loses_no_answer(
    client, session, project, model, monkeypatch
):
    write = run_execution._Execution._write
    tries = Counter()

    async def unreliable(self, values, **costs):
        tries[values["id"]] += 1
        if tries[values["id"]] == 1 and len(tries) == 1:
            # It's saved, but the confirmation never arrives.
            await write(self, values, **costs)
            raise OSError("The connection was lost")
        return await write(self, values, **costs)

    monkeypatch.setattr(run_execution._Execution, "_write", unreliable)
    run = await _set_up(client, session, project, cases=1, repeats=1)
    done = await _carry_out(client, session, project, run)
    assert done["status"] == "completed"
    assert len(model.asked) == 2
    assert Decimal(done["actualCostUsd"]) == 2 * ANSWER_COST


async def test_an_answer_bought_twice_is_saved_once_and_paid_twice(
    client, session, project, model
):
    """As when a worker loses its job to another one without noticing."""
    run = await _set_up(client, session, project, cases=1, repeats=1)
    await _start(client, project, run)
    job = await session.scalar(select(Job))
    await session.commit()
    await asyncio.gather(job_service.run(job), job_service.run(job))
    done = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert len(model.asked) == 4
    assert len(await _results(session)) == 2
    assert Decimal(done["actualCostUsd"]) == 4 * ANSWER_COST


async def test_another_projects_run_looks_missing(client, session, project, model):
    other = await create_workspace(session)
    other.run.status = RunStatus.PENDING
    await session.commit()
    theirs = {"id": str(other.run.id), "estimatedCostUsd": "1"}
    assert (await _start(client, project, theirs)).status_code == 404
    answers = await client.get(runs_path(project, other.run.id, "answers"))
    assert answers.status_code == 404


async def test_calls_that_time_out_count_towards_the_cap(
    client, session, project, model
):
    """The provider may have done the work, and want to be paid for it."""

    async def too_late():
        raise httpx2.ReadTimeout("No answer")

    model.reply = lambda prompt, before: too_late()
    run = await _set_up(
        client, session, project, cases=10, parallelCalls=1, spendingCapUsd="0.1"
    )
    done = await _carry_out(client, session, project, run)
    assert done["stopReason"] == "spending_cap_reached"
    assert Decimal(done["actualCostUsd"]) == 0
    # Each try was expected to cost a cent, and each call is tried four times.
    assert len(model.asked) == 12


async def test_a_stopped_run_doesnt_wait_for_a_busy_provider(
    client, session, project, model
):
    async def reply(prompt):
        if prompt == "current 0":
            return _fail(429, "insufficient_quota")
        await asyncio.sleep(0.2)
        return _fail(429, retry_after="300")

    model.reply = lambda prompt, before: reply(prompt)
    run = await _set_up(client, session, project, repeats=1)
    async with asyncio.timeout(10):
        done = await _carry_out(client, session, project, run)
    assert done["stopReason"] == "out_of_credit"


async def test_calls_that_are_tried_again_notice_changes_too(
    client, session, project, model, monkeypatch
):
    monkeypatch.setattr(run_execution, "CHECK_SECONDS", 0)
    monkeypatch.setattr(run_execution, "RETRY_WAITS_SECONDS", (1, 1, 1))

    async def reply():
        if len(model.asked) == 2:
            await session.execute(delete(Connection))
            await session.commit()
        return _fail(503)

    model.reply = lambda prompt, before: reply()
    run = await _set_up(client, session, project, cases=1, repeats=1)
    done = await _carry_out(client, session, project, run)
    assert done["stopReason"] == "connection_changed"
    assert len(model.asked) == 2


async def test_a_worker_that_stops_leaves_the_rest_to_another(
    client, session, project, model
):
    async def slow():
        await asyncio.sleep(0.3)
        return openai_reply()

    model.reply = lambda prompt, before: slow()
    run = await _set_up(client, session, project, cases=10, parallelCalls=5)
    await _start(client, project, run)
    worker = Worker()
    working = asyncio.create_task(worker.work())
    async with asyncio.timeout(20):
        while len(model.asked) < 6:
            await asyncio.sleep(0.01)
        worker.stop()
        await working

    # The calls that were underway were finished and saved, and no others made.
    assert len(model.asked) <= 15
    assert len(await _results(session)) == len(model.asked)
    job = await session.scalar(select(Job), execution_options={"populate_existing": 1})
    await session.commit()
    assert (job.status, job.attempts) == (JobStatus.QUEUED, 0)

    done = await _do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert len(model.asked) == 60
    assert Decimal(done["unreportedCostUsd"]) == 0


async def test_calls_that_are_cut_off_are_counted(client, session, project, model):
    async def slow():
        await asyncio.sleep(30)

    model.reply = lambda prompt, before: slow()
    run = await _set_up(client, session, project, parallelCalls=3)
    await _start(client, project, run)
    job = await session.scalar(select(Job))
    await session.commit()
    task = asyncio.create_task(job_service.run(job))
    async with asyncio.timeout(20):
        while len(model.asked) < 3:
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    shown = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert Decimal("0.03") < Decimal(shown["unreportedCostUsd"]) < Decimal("0.031")


async def test_a_run_ends_when_its_job_gives_up(client, session, project, model):
    runs = [await _set_up(client, session, project) for _ in range(2)]
    for run in runs:
        await _start(client, project, run)
    await session.execute(
        update(Job)
        .where(Job.payload["run_id"].astext == runs[0]["id"])
        .values(status=JobStatus.FAILED)
    )
    await session.commit()
    await run_execution_service.end_abandoned()
    found = [
        (await client.get(runs_path(project, run["id"]))).json()["data"] for run in runs
    ]
    assert [(run["status"], run["stopReason"]) for run in found] == [
        ("failed", "job_failed"),
        ("running", None),
    ]
    assert found[0]["finishedAt"]


def _start_worker(log) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "tests.runs.worker_process"],
        cwd=ROOT_DIR,
        env={**os.environ, "JOB_LEASE_SECONDS": "2"},
        stdout=log,
        stderr=subprocess.STDOUT,
    )


async def test_killing_a_worker_loses_and_repeats_no_answer(
    client, session, project, tmp_path
):
    run = await _set_up(client, session, project, cases=20, parallelCalls=5)
    await _start(client, project, run)

    async def count() -> int:
        found = await session.scalar(select(func.count()).select_from(Result))
        await session.commit()
        return found

    log_path = tmp_path / "workers.log"
    with log_path.open("wb") as log:
        workers = [_start_worker(log)]
        try:
            async with asyncio.timeout(25):
                while await count() < 20:
                    await asyncio.sleep(0.02)
                workers[0].kill()
                workers[0].wait()
                saved = {result.id for result in await _results(session)}
                assert len(saved) < 120

                workers.append(_start_worker(log))
                while (
                    await session.scalar(
                        select(Run.status).where(Run.id == uuid.UUID(run["id"]))
                    )
                    == RunStatus.RUNNING
                ):
                    await session.commit()
                    await asyncio.sleep(0.1)
        except TimeoutError:
            raise AssertionError(log_path.read_text()) from None
        finally:
            for process in workers:
                process.kill()
                process.wait()

    await session.commit()
    results = await _results(session)
    assert len(results) == 120
    assert saved <= {result.id for result in results}
    done = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert done["status"] == "completed"
    assert Decimal(done["actualCostUsd"]) == 120 * ANSWER_COST
