"""
The job queue. PostgreSQL holds the jobs and decides who runs them; Redis only
tells workers that there's something to do. Whatever happens to Redis, then,
no job is lost, and a message that arrives twice is harmless.

A job's life:

1. ``enqueue`` saves it in the caller's transaction. Its id goes to a Redis
   stream once that commits.
2. A worker ``receive``s the id and ``claim``s the job. Only one claim can
   succeed.
3. The worker holds the job on a lease and keeps renewing it. If the worker
   dies, the lease runs out and ``recover`` queues the job again.
4. The job is deleted when it succeeds, or retried later when it fails.

A job can still run twice: a worker may die after doing the work but before
saying so. Handlers must be safe to repeat.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from redis.exceptions import ResponseError
from sqlalchemy import ColumnElement, and_, case, delete, func, select, update

from api.database import AppSession, db
from api.redis import redis_db
from api.v1.models import Job, JobStatus
from api.v1.utils.config import config
from api.v1.utils.logger import get_logger
from api.v1.utils.text import storable

logger = get_logger("jobs")

# The waits before the first, second, and third retry. Then the job fails.
RETRY_WAITS_SECONDS = (10, 60, 300)

# How much older than the oldest message a job must be to count as lost by Redis.
# It allows for the two servers' clocks differing.
LOST_AFTER_SECONDS = 60

# The limit for Redis while rows are locked, or a request is waiting.
REDIS_TIMEOUT_SECONDS = 2
PUBLISH_BATCH = 500

_STREAM = "giusto:jobs"
_GROUP = "workers"

Handler = Callable[[Job], Awaitable[None]]


class PermanentJobError(Exception):
    """Raise from a handler when trying again can't help."""


class JobPaused(Exception):
    """Raise from a handler when the worker is stopping, so another one goes on."""


def _as_text(error: Exception) -> str:
    return storable(f"{type(error).__name__}: {error}"[:2000])


class JobService:
    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def handler(self, kind: str) -> Callable[[Handler], Handler]:
        """
        Register the function that runs one kind of job::

            @job_service.handler("runs.answer")
            async def answer_case(job: Job) -> None: ...

        It may run more than once for the same job.
        """

        def register(function: Handler) -> Handler:
            if kind in self._handlers:
                raise ValueError(f"{kind} already has a handler")
            self._handlers[kind] = function
            return function

        return register

    def can_run(self, job: Job) -> bool:
        return job.kind in self._handlers

    async def run(self, job: Job) -> None:
        """Run a job's handler."""
        await self._handlers[job.kind](job)

    def enqueue(
        self,
        session: AppSession,
        *,
        project_id: uuid.UUID,
        kind: str,
        payload: dict[str, Any],
    ) -> Job:
        """
        Add a job to the caller's transaction. A worker hears of it once the
        caller commits, and never if it rolls back.
        """
        job = Job(id=uuid.uuid4(), project_id=project_id, kind=kind, payload=payload)
        session.add(job)

        session.after_commit(self._publish_now)
        return job

    async def _publish_now(self) -> None:
        """Send new jobs at once, rather than when a worker next looks."""
        try:
            async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                while await self.publish_due() == PUBLISH_BATCH:
                    pass
        except Exception as error:
            # The jobs are saved, and a worker sends the ones that weren't.
            logger.warning(
                "Jobs not sent yet", extra={"error_type": type(error).__name__}
            )

    async def publish_due(self) -> int:
        """Send a batch of due jobs, new or retried, and return how many."""
        async with db.session() as session:
            job_ids = list(
                await session.scalars(
                    select(Job.id)
                    .where(
                        Job.status == JobStatus.QUEUED,
                        Job.published_at.is_(None),
                        Job.run_at <= func.now(),
                    )
                    .order_by(Job.run_at)
                    .limit(PUBLISH_BATCH)
                    # Leaves the jobs that another worker is sending.
                    .with_for_update(skip_locked=True)
                )
            )
            if not job_ids:
                return 0
            async with redis_db.client.pipeline(transaction=False) as pipeline:
                for job_id in job_ids:
                    pipeline.xadd(_STREAM, {"job_id": str(job_id)})
                async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                    await pipeline.execute()
            await session.execute(
                update(Job).where(Job.id.in_(job_ids)).values(published_at=func.now())
            )
            await session.commit()
            return len(job_ids)

    async def prepare(self) -> None:
        """Create the stream and its group of workers, if they don't exist."""
        try:
            await redis_db.client.xgroup_create(_STREAM, _GROUP, id="0", mkstream=True)
        except ResponseError as error:
            if "BUSYGROUP" not in str(error):
                raise

    async def receive(
        self, worker_id: str, *, limit: int, wait_ms: int = 1000
    ) -> list[tuple[str, uuid.UUID]]:
        """
        Return up to ``limit`` messages as (message id, job id), waiting a
        moment if there are none. Each must be acknowledged once its job has
        been claimed.
        """
        # First, messages whose worker died before it could claim the job.
        _, messages, *_ = await redis_db.client.xautoclaim(
            _STREAM,
            _GROUP,
            worker_id,
            min_idle_time=config.JOB_LEASE_SECONDS * 1000,
            count=limit,
        )
        if not messages:
            streams = await redis_db.client.xreadgroup(
                _GROUP, worker_id, {_STREAM: ">"}, count=limit, block=wait_ms
            )
            messages = streams[0][1] if streams else []
        return [
            (message_id, uuid.UUID(fields["job_id"])) for message_id, fields in messages
        ]

    async def acknowledge(self, message_id: str) -> None:
        """Remove a message whose job has been claimed, or needs no one."""
        async with redis_db.client.pipeline() as pipeline:
            pipeline.xack(_STREAM, _GROUP, message_id)
            pipeline.xdel(_STREAM, message_id)
            await pipeline.execute()

    async def leave(self, worker_id: str) -> None:
        """Remove a worker that is shutting down from the group."""
        # Removing it would also drop any messages it still holds, so a worker
        # that has some stays until another one takes them over.
        held = await redis_db.client.xpending_range(
            _STREAM, _GROUP, min="-", max="+", count=1, consumername=worker_id
        )
        if not held:
            await redis_db.client.xgroup_delconsumer(_STREAM, _GROUP, worker_id)

    async def claim(self, job_id: uuid.UUID, worker_id: str) -> Job | None:
        """
        Take a job, or return None if it's finished, taken, or not due yet.
        PostgreSQL lets only one worker through.
        """
        async with db.session() as session:
            job = await session.scalar(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status == JobStatus.QUEUED,
                    Job.run_at <= func.now(),
                )
                .values(
                    status=JobStatus.RUNNING,
                    attempts=Job.attempts + 1,
                    worker_id=worker_id,
                    lease_expires_at=self._new_lease(),
                )
                .returning(Job)
            )
            await session.commit()
            return job

    async def renew(self, job: Job) -> bool:
        """Extend a job's lease. False means this worker no longer has it."""
        async with db.session() as session:
            result = await session.execute(
                update(Job)
                .where(self._is_ours(job))
                .values(lease_expires_at=self._new_lease())
            )
            await session.commit()
            return result.rowcount == 1

    async def complete(self, job: Job) -> bool:
        """Delete a finished job. False means another worker has taken it over."""
        async with db.session() as session:
            result = await session.execute(delete(Job).where(self._is_ours(job)))
            await session.commit()
            return result.rowcount == 1

    async def fail(self, job: Job, error: Exception) -> JobStatus:
        """Queue a failed job to run again later, or give up on it."""
        retry = job.attempts <= len(RETRY_WAITS_SECONDS) and not isinstance(
            error, PermanentJobError
        )
        status = JobStatus.QUEUED if retry else JobStatus.FAILED
        wait = RETRY_WAITS_SECONDS[job.attempts - 1] if retry else 0
        async with db.session() as session:
            await session.execute(
                update(Job)
                .where(self._is_ours(job))
                .values(
                    status=status,
                    run_at=func.now() + timedelta(seconds=wait),
                    published_at=None,
                    worker_id=None,
                    lease_expires_at=None,
                    last_error=_as_text(error),
                )
            )
            await session.commit()
        return status

    async def release(self, job: Job, *, wait_seconds: float = 0) -> None:
        """Give back a job that didn't get to run. It doesn't use up an attempt."""
        async with db.session() as session:
            await session.execute(
                update(Job)
                .where(self._is_ours(job))
                .values(
                    status=JobStatus.QUEUED,
                    attempts=Job.attempts - 1,
                    run_at=func.now() + timedelta(seconds=wait_seconds),
                    published_at=None,
                    worker_id=None,
                    lease_expires_at=None,
                )
            )
            await session.commit()

    async def recover(self) -> None:
        """Queue the jobs of workers that died, and resend those Redis lost."""
        # Messages are in order, so a job sent before the oldest one that's left
        # has no message. An id starts with its time in milliseconds.
        async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
            oldest = await redis_db.client.xrange(_STREAM, count=1)
        oldest_sent_at = (
            datetime.fromtimestamp(int(oldest[0][0].split("-")[0]) / 1000, timezone.utc)
            if oldest
            else func.now()
        )
        async with db.session() as session:
            out_of_attempts = Job.attempts > len(RETRY_WAITS_SECONDS)
            await session.execute(
                update(Job)
                .where(
                    Job.status == JobStatus.RUNNING,
                    Job.lease_expires_at < func.now(),
                )
                .values(
                    # Counting the attempt stops a job that crashes its worker
                    # from doing so for ever.
                    status=case(
                        (out_of_attempts, JobStatus.FAILED.value),
                        else_=JobStatus.QUEUED.value,
                    ),
                    published_at=None,
                    worker_id=None,
                    lease_expires_at=None,
                    last_error="The worker stopped before the job finished",
                )
            )
            await session.execute(
                update(Job)
                .where(
                    Job.status == JobStatus.QUEUED,
                    Job.published_at
                    < oldest_sent_at - timedelta(seconds=LOST_AFTER_SECONDS),
                )
                .values(published_at=None)
            )
            await session.commit()

    @staticmethod
    def _new_lease() -> ColumnElement[Any]:
        return func.now() + timedelta(seconds=config.JOB_LEASE_SECONDS)

    @staticmethod
    def _is_ours(job: Job) -> ColumnElement[bool]:
        """Match a job only while the attempt that claimed it still has it."""
        return and_(
            Job.id == job.id,
            Job.status == JobStatus.RUNNING,
            Job.worker_id == job.worker_id,
            Job.attempts == job.attempts,
        )


job_service = JobService()

__all__ = ["JobPaused", "PermanentJobError", "job_service"]
