"""The worker's loop, run inside the test."""

import asyncio
import logging
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from api.v1.models import Job, JobStatus
from api.v1.services import jobs
from api.v1.services.jobs import job_service
from tests.factories import create_project
from worker import Worker


@pytest.fixture
def handlers(monkeypatch) -> dict:
    """The registered handlers, emptied for one test."""
    registered = {}
    monkeypatch.setattr(job_service, "_handlers", registered)
    return registered


@pytest.fixture
def three_at_once(monkeypatch) -> None:
    """Request this before ``worker``, which reads the limit when it starts."""
    monkeypatch.setattr(jobs.config, "WORKER_CONCURRENCY", 3)


@pytest.fixture
async def worker():
    running = Worker()
    task = asyncio.create_task(running.work())
    yield running
    running.stop()
    await asyncio.wait_for(task, 15)


@pytest.fixture
async def enqueue(session):
    project = await create_project(session)
    await session.commit()

    async def add(kind: str, count: int = 1) -> None:
        for number in range(count):
            job_service.enqueue(
                session, project_id=project.id, kind=kind, payload={"n": number}
            )
        await session.commit()

    return add


async def _wait_for_jobs(session, *, left: int, status=None) -> list[Job]:
    query = select(Job).execution_options(populate_existing=True)
    if status:
        query = query.where(Job.status == status)
    async with asyncio.timeout(15):
        while True:
            found = list(await session.scalars(query))
            await session.commit()
            if len(found) == left:
                return found
            await asyncio.sleep(0.05)


async def test_every_job_runs_within_the_limit(
    session, handlers, enqueue, three_at_once, worker
):
    ran, now_running, most_running = [], 0, 0

    async def handler(job: Job) -> None:
        nonlocal now_running, most_running
        now_running += 1
        most_running = max(most_running, now_running)
        # Long enough for jobs to overlap on a busy machine.
        await asyncio.sleep(0.3)
        now_running -= 1
        ran.append(job.payload["n"])

    handlers["test.count"] = handler
    await enqueue("test.count", count=10)
    await _wait_for_jobs(session, left=0)

    assert sorted(ran) == list(range(10))
    assert most_running == 3


async def test_a_failed_job_runs_again(session, handlers, enqueue, worker, monkeypatch):
    monkeypatch.setattr(jobs, "RETRY_WAITS_SECONDS", (0, 0, 0))
    attempts = []

    async def handler(job: Job) -> None:
        attempts.append(job.attempts)
        if job.attempts < 3:
            raise RuntimeError("Try later")

    handlers["test.flaky"] = handler
    await enqueue("test.flaky")
    await _wait_for_jobs(session, left=0)

    assert attempts == [1, 2, 3]


async def test_a_job_without_a_handler_waits_for_a_newer_worker(
    session, handlers, enqueue, worker
):
    await enqueue("test.unknown")

    postponed = select(Job).where(Job.run_at > func.now() + timedelta(seconds=10))
    async with asyncio.timeout(15):
        while not (job := await session.scalar(postponed)):
            await session.commit()
            await asyncio.sleep(0.05)

    assert (job.status, job.attempts) == (JobStatus.QUEUED, 0)


async def test_a_handler_that_cancels_itself_has_failed(
    session, handlers, enqueue, worker, monkeypatch
):
    monkeypatch.setattr(jobs, "RETRY_WAITS_SECONDS", (0,))
    runs = 0

    async def handler(job: Job) -> None:
        nonlocal runs
        runs += 1
        raise asyncio.CancelledError

    handlers["test.cancelled"] = handler
    await enqueue("test.cancelled")
    await _wait_for_jobs(session, left=1, status=JobStatus.FAILED)

    assert runs == 2


async def test_finished_work_is_not_repeated_after_a_database_error(
    session, handlers, enqueue, worker, monkeypatch
):
    runs, failures = 0, 0
    complete = job_service.complete

    async def flaky_complete(job: Job) -> bool:
        nonlocal failures
        if not failures:
            failures += 1
            raise ConnectionError
        return await complete(job)

    async def handler(job: Job) -> None:
        nonlocal runs
        runs += 1

    monkeypatch.setattr(job_service, "complete", flaky_complete)
    handlers["test.once"] = handler
    await enqueue("test.once")
    await _wait_for_jobs(session, left=0)

    assert (runs, failures) == (1, 1)


async def test_a_claimed_job_runs_even_if_redis_then_fails(
    session, handlers, enqueue, worker, monkeypatch
):
    async def unavailable(message_id: str) -> None:
        raise ConnectionError

    async def handler(job: Job) -> None:
        pass

    monkeypatch.setattr(job_service, "acknowledge", unavailable)
    handlers["test.nothing"] = handler
    await enqueue("test.nothing")

    await _wait_for_jobs(session, left=0)


async def test_private_text_in_an_error_stays_out_of_the_logs(
    session, handlers, enqueue, worker, monkeypatch, caplog
):
    monkeypatch.setattr(jobs.config, "JOB_LEASE_SECONDS", 1)
    monkeypatch.setattr(logging.getLogger("app"), "propagate", True)
    tried = asyncio.Event()

    async def broken_fail(job: Job, error: Exception) -> None:
        tried.set()
        raise ConnectionError("database went away")

    async def handler(job: Job) -> None:
        raise ValueError("private customer text")

    monkeypatch.setattr(job_service, "fail", broken_fail)
    handlers["test.private"] = handler
    await enqueue("test.private")
    await asyncio.wait_for(tried.wait(), 15)
    async with asyncio.timeout(15):
        while "Couldn't handle a job" not in caplog.text:
            await asyncio.sleep(0.05)

    assert "database went away" in caplog.text
    assert "private customer text" not in caplog.text


async def test_a_long_job_keeps_its_lease(
    session, handlers, enqueue, worker, monkeypatch
):
    monkeypatch.setattr(jobs.config, "JOB_LEASE_SECONDS", 1)
    starts = 0

    async def handler(job: Job) -> None:
        nonlocal starts
        starts += 1
        await asyncio.sleep(2.5)

    handlers["test.long"] = handler
    await enqueue("test.long")
    await _wait_for_jobs(session, left=0)

    assert starts == 1


async def test_stopping_returns_a_job_that_takes_too_long(
    session, handlers, enqueue, monkeypatch
):
    monkeypatch.setattr(jobs.config, "WORKER_SHUTDOWN_SECONDS", 0.1)
    started = asyncio.Event()

    async def handler(job: Job) -> None:
        started.set()
        await asyncio.sleep(60)

    handlers["test.endless"] = handler
    worker = Worker()
    task = asyncio.create_task(worker.work())
    await enqueue("test.endless")
    await asyncio.wait_for(started.wait(), 15)

    worker.stop()
    await asyncio.wait_for(task, 15)

    [job] = await _wait_for_jobs(session, left=1, status=JobStatus.QUEUED)
    assert job.attempts == 0


async def test_stopping_turns_away_a_job_that_is_still_being_claimed(
    session, handlers, enqueue, monkeypatch
):
    monkeypatch.setattr(jobs.config, "WORKER_SHUTDOWN_SECONDS", 0.1)
    claiming = asyncio.Event()
    claim = job_service.claim
    started = False

    async def slow_claim(job_id, worker_id):
        claiming.set()
        await asyncio.sleep(3)
        return await claim(job_id, worker_id)

    async def handler(job: Job) -> None:
        nonlocal started
        started = True
        await asyncio.sleep(60)

    monkeypatch.setattr(job_service, "claim", slow_claim)
    handlers["test.late"] = handler
    worker = Worker()
    task = asyncio.create_task(worker.work())
    await enqueue("test.late")
    await asyncio.wait_for(claiming.wait(), 15)

    worker.stop()
    await asyncio.wait_for(task, 15)

    assert not started
    [job] = await _wait_for_jobs(session, left=1, status=JobStatus.QUEUED)
    assert job.attempts == 0


async def test_stopping_does_not_wait_for_an_unresponsive_redis(monkeypatch):
    reading = asyncio.Event()

    async def hang(*args, **kwargs):
        reading.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(job_service, "receive", hang)
    worker = Worker()
    task = asyncio.create_task(worker.work())
    await asyncio.wait_for(reading.wait(), 15)

    worker.stop()

    await asyncio.wait_for(task, 10)
