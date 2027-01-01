"""What PostgreSQL and Redis hold as a job moves through the queue."""

import asyncio
import time
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from api.redis import redis_db
from api.v1.models import Job, JobStatus, Project
from api.v1.services import jobs
from api.v1.services.jobs import PermanentJobError, job_service
from tests.factories import create_project


@pytest.fixture
async def project(session) -> Project:
    await job_service.prepare()
    created = await create_project(session)
    await session.commit()
    return created


def _enqueue(session, project) -> Job:
    return job_service.enqueue(
        session, project_id=project.id, kind="test.nothing", payload={}
    )


async def _receive(worker_id="worker-1"):
    return await job_service.receive(worker_id, limit=10, wait_ms=50)


async def _saved(session, job) -> Job | None:
    return await session.scalar(
        select(Job).where(Job.id == job.id).execution_options(populate_existing=True)
    )


async def _change(session, job, **values) -> None:
    await session.execute(update(Job).where(Job.id == job.id).values(**values))
    await session.commit()


async def _messages_left() -> int:
    return await redis_db.client.xlen("giusto:jobs")


async def test_a_job_is_sent_only_after_the_commit(session, project):
    job = _enqueue(session, project)
    await session.flush()
    assert await _receive() == []

    await session.commit()

    assert [job_id for _, job_id in await _receive()] == [job.id]


async def test_a_rollback_drops_the_job_but_not_the_next_one(session, project):
    project_id = project.id
    job_service.enqueue(session, project_id=project_id, kind="test.nothing", payload={})
    await session.rollback()
    kept = job_service.enqueue(
        session, project_id=project_id, kind="test.nothing", payload={}
    )
    kept_id = kept.id
    await session.commit()

    assert [job_id for _, job_id in await _receive()] == [kept_id]


async def test_only_one_worker_can_claim_a_job(session, project):
    job = _enqueue(session, project)
    await session.commit()

    claims = await asyncio.gather(
        *(job_service.claim(job.id, f"worker-{number}") for number in range(5))
    )

    assert len([claim for claim in claims if claim]) == 1


async def test_a_finished_job_leaves_nothing_behind(session, project):
    job = _enqueue(session, project)
    await session.commit()
    [(message_id, job_id)] = await _receive()
    claimed = await job_service.claim(job_id, "worker-1")
    await job_service.acknowledge(message_id)

    assert await job_service.complete(claimed)

    assert await _saved(session, job) is None
    assert await _messages_left() == 0


async def test_a_failing_job_waits_longer_each_time_and_then_stops(session, project):
    job = _enqueue(session, project)
    await session.commit()

    waits = []
    for _ in range(4):
        claimed = await job_service.claim(job.id, "worker-1")
        await job_service.fail(claimed, RuntimeError("Timed out"))
        saved = await _saved(session, job)
        if saved.status == JobStatus.QUEUED:
            now = await session.scalar(select(func.now()))
            waits.append((saved.run_at - now).total_seconds())
            assert await job_service.claim(job.id, "worker-1") is None, "not due"
            await _change(session, job, run_at=func.now())

    assert waits == pytest.approx([10, 60, 300], abs=2)
    assert saved.status == JobStatus.FAILED
    assert saved.attempts == 4
    assert saved.last_error == "RuntimeError: Timed out"


async def test_a_permanent_error_is_not_retried(session, project):
    job = _enqueue(session, project)
    await session.commit()
    claimed = await job_service.claim(job.id, "worker-1")

    status = await job_service.fail(claimed, PermanentJobError("Bad key"))

    assert status == JobStatus.FAILED


async def test_a_retry_is_sent_again_when_due(session, project):
    job = _enqueue(session, project)
    await session.commit()
    [(message_id, _)] = await _receive()
    claimed = await job_service.claim(job.id, "worker-1")
    await job_service.acknowledge(message_id)
    await job_service.fail(claimed, RuntimeError())
    assert await job_service.publish_due() == 0

    await _change(session, job, run_at=func.now())

    assert await job_service.publish_due() == 1
    assert [job_id for _, job_id in await _receive()] == [job.id]


async def test_a_dead_workers_job_is_queued_again(session, project):
    job = _enqueue(session, project)
    await session.commit()
    dead = await job_service.claim(job.id, "worker-1")
    await job_service.recover()
    assert (await _saved(session, job)).status == JobStatus.RUNNING

    await _change(session, job, lease_expires_at=func.now() - timedelta(seconds=1))
    await job_service.recover()
    second = await job_service.claim(job.id, "worker-2")

    assert second.attempts == 2
    # The first worker was only slow. It must not touch the job any more.
    assert not await job_service.renew(dead)
    assert not await job_service.complete(dead)
    await job_service.fail(dead, RuntimeError())
    assert (await _saved(session, job)).worker_id == "worker-2"


async def test_a_job_that_keeps_killing_workers_is_given_up(session, project):
    job = _enqueue(session, project)
    await session.commit()
    await job_service.claim(job.id, "worker-1")
    expired = func.now() - timedelta(seconds=1)
    await _change(session, job, attempts=4, lease_expires_at=expired)

    await job_service.recover()

    assert (await _saved(session, job)).status == JobStatus.FAILED


async def test_an_interrupted_job_does_not_use_up_an_attempt(session, project):
    job = _enqueue(session, project)
    await session.commit()
    claimed = await job_service.claim(job.id, "worker-1")

    await job_service.release(claimed)

    saved = await _saved(session, job)
    assert (saved.status, saved.attempts) == (JobStatus.QUEUED, 0)
    assert await job_service.publish_due() == 1


async def test_jobs_survive_losing_everything_in_redis(session, project):
    job = _enqueue(session, project)
    await session.commit()
    await redis_db.client.flushdb()
    await job_service.prepare()

    await job_service.recover()
    assert await job_service.publish_due() == 0, "it may still be on its way"

    long_ago = func.now() - timedelta(seconds=jobs.LOST_AFTER_SECONDS + 1)
    await _change(session, job, published_at=long_ago)
    await job_service.recover()

    assert await job_service.publish_due() == 1
    assert [job_id for _, job_id in await _receive()] == [job.id]


async def test_an_old_job_in_a_long_queue_is_not_sent_twice(session, project):
    job = _enqueue(session, project)
    await session.commit()
    # Make both the job and its message ten minutes old.
    await redis_db.client.flushdb()
    await job_service.prepare()
    sent_at = int((time.time() - 600) * 1000)
    await redis_db.client.xadd(
        "giusto:jobs", {"job_id": str(job.id)}, id=f"{sent_at}-0"
    )
    await _change(session, job, published_at=func.now() - timedelta(minutes=10))

    await job_service.recover()

    assert await job_service.publish_due() == 0


async def test_a_lost_job_is_sent_again_on_a_busy_queue(session, project):
    lost = _enqueue(session, project)
    await session.commit()
    await redis_db.client.flushdb()
    await job_service.prepare()
    newer = _enqueue(session, project)
    await session.commit()
    long_ago = func.now() - timedelta(seconds=jobs.LOST_AFTER_SECONDS + 5)
    await _change(session, lost, published_at=long_ago)

    await job_service.recover()

    assert await job_service.publish_due() == 1
    assert [job_id for _, job_id in await _receive()] == [newer.id, lost.id]


async def test_an_unresponsive_redis_does_not_keep_jobs_locked(
    session, project, monkeypatch
):
    job = _enqueue(session, project)
    await session.flush()
    session.info.clear()
    await session.commit()

    async def hang(*args, **kwargs):
        await asyncio.sleep(60)

    monkeypatch.setattr(jobs, "REDIS_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr("redis.asyncio.client.Pipeline.execute", hang)
    monkeypatch.setattr(redis_db.client, "xrange", hang)

    for step in (job_service.publish_due, job_service.recover):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(step(), 5)
    async with asyncio.timeout(5):
        await session.delete(job)
        await session.commit()


async def test_an_error_with_unsaveable_text_is_recorded(session, project):
    job = _enqueue(session, project)
    await session.commit()
    claimed = await job_service.claim(job.id, "worker-1")

    await job_service.fail(claimed, PermanentJobError("Bad \x00 and \ud800"))

    saved = await _saved(session, job)
    assert saved.status == JobStatus.FAILED
    assert saved.last_error == "PermanentJobError: Bad \ufffd and ?"


async def test_a_commit_succeeds_while_redis_is_down(session, project, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(redis_db.client, "pipeline", unavailable)
        job = _enqueue(session, project)
        await session.commit()
    assert (await _saved(session, job)).published_at is None

    assert await job_service.publish_due() == 1


async def test_an_unclaimed_message_moves_to_another_worker(
    session, project, monkeypatch
):
    job = _enqueue(session, project)
    await session.commit()
    assert len(await _receive("worker-1")) == 1
    await job_service.leave("worker-1")
    assert await _receive("worker-2") == []

    monkeypatch.setattr(jobs.config, "JOB_LEASE_SECONDS", 0)

    assert [job_id for _, job_id in await _receive("worker-2")] == [job.id]
