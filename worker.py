"""
The worker process: runs background jobs, apart from the API but with the same
code, settings, and database. Start as many as needed with::

    uv run python worker.py

``api/v1/services/jobs.py`` explains how the queue works.
"""

import asyncio
import os
import signal
import socket
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from redis.exceptions import RedisError

from api.database import db
from api.redis import redis_db
from api.v1.models import Job
from api.v1.services.heartbeat import HEARTBEAT_SECONDS, heartbeat_service
from api.v1.services.jobs import JobPaused, job_service
from api.v1.services.providers import provider_service
from api.v1.services.run_execution import run_execution_service
from api.v1.utils.config import config
from api.v1.utils.logger import get_logger, setup_logger

logger = get_logger("worker")

# How often to look for retries that are due and jobs that need recovering.
SWEEP_SECONDS = 1

# How long to put off a job that this worker has no handler for. A newer worker,
# still being deployed, may have one.
UNKNOWN_KIND_WAIT_SECONDS = 30

# How long the current heartbeat, sweep, or read may take once asked to stop.
STEP_STOP_SECONDS = 2


class Worker:
    """Runs jobs until ``stop()`` is called."""

    def __init__(self) -> None:
        # The random part keeps ids unique when containers reuse a name and pid.
        self.id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stopping = asyncio.Event()
        # One task per message, and inside it one for the job's handler.
        self._messages: set[asyncio.Task] = set()
        self._handlers: set[asyncio.Task] = set()
        # Handlers this worker cancelled, as opposed to ones that failed.
        self._interrupted: set[asyncio.Task] = set()
        self._out_of_time = False

    def stop(self) -> None:
        self._stopping.set()

    async def run(self) -> None:
        """Connect, work until stopped, and clean up. Raises if it can't connect."""
        redis_db.open()
        try:
            # A job can use one connection for its work while another renews its
            # lease. Waiting for a free one could cost it the lease.
            await db.connect(
                pool_size=config.WORKER_CONCURRENCY,
                max_overflow=config.WORKER_CONCURRENCY + 5,
            )
            await redis_db.client.ping()
            await self.work()
        finally:
            await provider_service.close()
            await redis_db.close()
            await db.disconnect()

    async def work(self) -> None:
        """Run jobs until stopped, then let the running ones finish."""
        logger.info("Worker started", extra={"worker_id": self.id})
        loops = [
            asyncio.create_task(self._repeat(self._beat, every=HEARTBEAT_SECONDS)),
            asyncio.create_task(self._repeat(self._sweep, every=SWEEP_SECONDS)),
            asyncio.create_task(self._repeat(self._receive)),
        ]
        await self._stopping.wait()
        run_execution_service.pause_all()
        await asyncio.wait(loops, timeout=STEP_STOP_SECONDS)
        for loop in loops:
            loop.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        await self._finish_running()
        await self._say_goodbye()
        logger.info("Worker stopped", extra={"worker_id": self.id})

    async def _repeat(
        self, step: Callable[[], Awaitable[None]], every: float = 0
    ) -> None:
        """Repeat a step until stopped. Redis or the database may come back."""
        while not self._stopping.is_set():
            wait = every
            try:
                await step()
            except Exception:
                logger.warning(
                    "Worker step failed", extra={"step": step.__name__}, exc_info=True
                )
                wait = max(every, 1)
            if wait:
                try:
                    await asyncio.wait_for(self._stopping.wait(), wait)
                except TimeoutError:
                    pass

    async def _beat(self) -> None:
        await heartbeat_service.beat(self.id)

    async def _sweep(self) -> None:
        await run_execution_service.end_abandoned()
        await job_service.recover()
        await job_service.publish_due()

    async def _receive(self) -> None:
        """Start as many waiting jobs as there's room for."""
        room = config.WORKER_CONCURRENCY - len(self._messages)
        if room <= 0:
            await asyncio.wait(
                self._messages, timeout=1, return_when=asyncio.FIRST_COMPLETED
            )
            return
        # Costs little, and restores the group if Redis lost it.
        await job_service.prepare()
        for message_id, job_id in await job_service.receive(self.id, limit=room):
            task = asyncio.create_task(self._handle(message_id, job_id))
            self._messages.add(task)
            task.add_done_callback(self._messages.discard)

    async def _handle(self, message_id: str, job_id: uuid.UUID) -> None:
        try:
            job = await job_service.claim(job_id, self.id)
            try:
                await job_service.acknowledge(message_id)
            except (RedisError, OSError):
                # The message will come back, and find the job taken or gone.
                logger.warning("Couldn't acknowledge a message", exc_info=True)
            if job is not None:
                await self._run_job(job)
        except Exception:
            # The message or the lease runs out, and the job is run again.
            logger.exception("Couldn't handle a job", extra={"job_id": str(job_id)})

    async def _run_job(self, job: Job) -> None:
        details = {"job_id": str(job.id), "kind": job.kind, "attempt": job.attempts}
        if self._stopping.is_set():
            await job_service.release(job)
            return
        if not job_service.can_run(job):
            await job_service.release(job, wait_seconds=UNKNOWN_KIND_WAIT_SECONDS)
            logger.warning("No handler for this kind of job", extra=details)
            return

        handler = asyncio.create_task(job_service.run(job))
        self._handlers.add(handler)
        lease = asyncio.create_task(self._keep_lease(job, handler))
        try:
            # Unlike awaiting the handler, this doesn't raise its error, so a
            # later failure can't log that error, and its private text, with it.
            await asyncio.wait([handler])
            await self._save_outcome(job, handler, details)
        finally:
            lease.cancel()
            self._handlers.discard(handler)
            self._interrupted.discard(handler)

    async def _save_outcome(
        self, job: Job, handler: asyncio.Task, details: dict[str, Any]
    ) -> None:
        if handler.cancelled() and handler in self._interrupted:
            # Does nothing if the job was lost to another worker.
            await self._save(lambda: job_service.release(job))
            logger.warning("Job interrupted", extra=details)
            return

        if handler.cancelled():
            error = RuntimeError("The handler was cancelled")
        else:
            error = handler.exception()

        if isinstance(error, JobPaused):
            await self._save(lambda: job_service.release(job))
            logger.info("Job left to another worker", extra=details)
        elif error is not None:
            status = await self._save(lambda: job_service.fail(job, error))
            logger.warning(
                "Job failed",
                extra={
                    **details,
                    "error_type": type(error).__name__,
                    "job_status": status.value,
                },
            )
        elif await self._save(lambda: job_service.complete(job)):
            logger.info("Job finished", extra=details)
        else:
            logger.warning("Job finished, but was no longer ours", extra=details)

    async def _save[T](self, step: Callable[[], Awaitable[T]]) -> T:
        """
        Save a job's outcome, trying again for as long as a lease lasts. Work
        that's done would otherwise be repeated after a brief database error.
        """
        clock = asyncio.get_running_loop().time
        give_up_at = clock() + config.JOB_LEASE_SECONDS
        while True:
            try:
                return await step()
            except Exception:
                if self._out_of_time or clock() >= give_up_at:
                    raise
                await asyncio.sleep(1)

    def _interrupt(self, handler: asyncio.Task) -> None:
        self._interrupted.add(handler)
        handler.cancel()

    async def _keep_lease(self, job: Job, handler: asyncio.Task) -> None:
        """Renew a job's lease, and stop its handler if another worker has it."""
        while True:
            await asyncio.sleep(config.JOB_LEASE_SECONDS / 3)
            try:
                if not await job_service.renew(job):
                    self._interrupt(handler)
                    return
            except Exception:
                logger.warning(
                    "Couldn't renew a lease",
                    extra={"job_id": str(job.id)},
                    exc_info=True,
                )

    async def _finish_running(self) -> None:
        """Wait for running jobs, then interrupt the ones that take too long."""
        if not self._messages:
            return
        await asyncio.wait(self._messages, timeout=config.WORKER_SHUTDOWN_SECONDS)
        self._out_of_time = True
        for handler in self._handlers:
            self._interrupt(handler)
        await asyncio.gather(*self._messages)

    async def _say_goodbye(self) -> None:
        try:
            async with asyncio.timeout(STEP_STOP_SECONDS):
                await heartbeat_service.remove(self.id)
                await job_service.leave(self.id)
        except (RedisError, OSError):
            logger.warning("Couldn't leave Redis; the heartbeat will expire")


async def main() -> None:
    worker = Worker()
    loop = asyncio.get_running_loop()
    # Windows has no loop.add_signal_handler, so this works the same everywhere.
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)
    for signal_number in signals:
        signal.signal(signal_number, lambda *_: loop.call_soon_threadsafe(worker.stop))
    await worker.run()


if __name__ == "__main__":
    setup_logger(config.LOG_LEVEL)
    asyncio.run(main())
