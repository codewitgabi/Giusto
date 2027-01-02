import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable

from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from api.database import AppSession, db
from api.redis import redis_db
from api.v1.models import Result, Run, RunStatus, RunVersion, TestCase
from api.v1.schemas.run import RunProgress
from api.v1.utils.logger import get_logger

logger = get_logger("run_progress")

FINISHED = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}

# A busy run changes many times a second, which is more than anyone can read.
MIN_SECONDS_BETWEEN_UPDATES = 0.5

# How often to look for changes that Redis didn't announce.
REFRESH_SECONDS = 5

REDIS_TIMEOUT_SECONDS = 2


class RunProgressService:
    """
    Follows runs as they happen. Redis only announces that a run changed; the
    numbers always come from PostgreSQL. A client that reconnects therefore
    gets the current state at once, and losing Redis only makes updates slower.
    """

    async def announce(self, run_id: uuid.UUID) -> None:
        """Tell anyone watching that a run's saved state has changed."""
        try:
            async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                await redis_db.client.publish(self._channel(run_id), "changed")
        except (RedisError, OSError) as error:
            logger.warning(
                "Couldn't announce progress",
                extra={"run_id": str(run_id), "error_type": type(error).__name__},
            )

    async def find_run(
        self, session: AppSession, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> Run | None:
        """Return a run, or None if the project doesn't have it."""
        return await session.scalar(
            select(Run).where(Run.id == run_id, Run.project_id == project_id)
        )

    async def get(
        self, session: AppSession, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> RunProgress | None:
        """Return a run's progress, or None if the project doesn't have it."""
        cases = (
            select(func.count())
            .where(TestCase.dataset_version_id == Run.dataset_version_id)
            .scalar_subquery()
        )
        versions = (
            select(func.count()).where(RunVersion.run_id == Run.id).scalar_subquery()
        )
        completed = (
            select(func.count()).where(Result.run_id == Run.id).scalar_subquery()
        )
        failed = (
            select(func.count())
            .where(Result.run_id == Run.id, Result.error.is_not(None))
            .scalar_subquery()
        )
        row = (
            await session.execute(
                select(
                    Run.status,
                    Run.is_cancelling,
                    Run.stop_reason,
                    Run.actual_cost_usd,
                    (cases * versions * Run.repeats).label("total"),
                    completed.label("completed"),
                    failed.label("failed"),
                ).where(Run.id == run_id, Run.project_id == project_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return RunProgress(
            status=row.status,
            cancelling=row.is_cancelling,
            finished=row.status in FINISHED,
            stop_reason=row.stop_reason,
            total=row.total,
            completed=row.completed,
            failed=row.failed,
            actual_cost_usd=row.actual_cost_usd,
        )

    async def watch(
        self,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        is_allowed: Callable[[AppSession], Awaitable[bool]],
    ) -> AsyncGenerator[RunProgress]:
        """
        Yield a run's progress now and after each change, until it finishes or
        ``is_allowed`` says the viewer has lost access. Close it when done, as it holds a Redis connection.
        """
        sent = None
        async with redis_db.listener.pubsub() as changes:
            # Listening starts before the first read, so no change falls between.
            listening = await self._listen(changes, run_id)
            while True:
                try:
                    # A session is held only for the read: a run can take hours.
                    async with db.session() as session:
                        if not await is_allowed(session):
                            return
                        progress = await self.get(session, project_id, run_id)
                except (SQLAlchemyError, OSError):
                    # Ending the stream here could make the browser give up on it.
                    logger.warning(
                        "Couldn't read progress",
                        extra={"run_id": str(run_id)},
                        exc_info=True,
                    )
                    await asyncio.sleep(REFRESH_SECONDS)
                    continue
                if progress is None:
                    return
                if progress != sent:
                    yield progress
                    sent = progress
                if progress.finished:
                    return
                if listening:
                    listening = await self._wait_for_change(changes, run_id)
                else:
                    await asyncio.sleep(REFRESH_SECONDS)

    async def _listen(self, changes: PubSub, run_id: uuid.UUID) -> bool:
        """Subscribe to a run. If that fails, its progress is polled instead."""
        try:
            async with asyncio.timeout(REDIS_TIMEOUT_SECONDS):
                await changes.subscribe(self._channel(run_id))
            return True
        except (RedisError, OSError) as error:
            self._warn_about_polling(run_id, error)
            return False

    async def _wait_for_change(self, changes: PubSub, run_id: uuid.UUID) -> bool:
        """
        Wait for an announcement, but never longer than the refresh time.
        Returns False if Redis can no longer be heard.
        """
        try:
            await changes.get_message(timeout=REFRESH_SECONDS)
            await asyncio.sleep(MIN_SECONDS_BETWEEN_UPDATES)
            # One read covers every announcement made in the meantime.
            while await changes.get_message(timeout=0):
                pass
            return True
        except (RedisError, OSError) as error:
            self._warn_about_polling(run_id, error)
            return False

    @staticmethod
    def _warn_about_polling(run_id: uuid.UUID, error: Exception) -> None:
        logger.warning(
            "Polling for progress, as Redis can't be heard",
            extra={"run_id": str(run_id), "error_type": type(error).__name__},
        )

    @staticmethod
    def _channel(run_id: uuid.UUID) -> str:
        return f"giusto:runs:{run_id}"


run_progress_service = RunProgressService()

__all__ = ["run_progress_service"]
