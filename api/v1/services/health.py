import asyncio
import time
from collections.abc import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.redis import redis_db
from api.v1.schemas.health import HealthCheck, HealthChecks, HealthReport
from api.v1.services.heartbeat import heartbeat_service
from api.v1.utils.logger import get_logger

logger = get_logger("health")

CHECK_TIMEOUT_SECONDS = 5


class HealthService:
    """Checks the database, Redis, and the workers."""

    async def run_checks(self, session: AsyncSession) -> HealthReport:
        """
        Run every check. ``status`` is down without the database, degraded
        when only background work is affected, and otherwise ok.
        """

        async def query_database() -> None:
            await session.execute(text("SELECT 1"))

        database, redis, worker = await asyncio.gather(
            self._check("database", query_database),
            self._check("redis", self._ping_redis),
            self._check("worker", self._find_worker),
        )
        if database.status != "ok":
            status = "down"
        elif redis.status != "ok" or worker.status != "ok":
            status = "degraded"
        else:
            status = "ok"
        return HealthReport(
            status=status,
            checks=HealthChecks(database=database, redis=redis, worker=worker),
        )

    async def _check(
        self, name: str, check: Callable[[], Awaitable[None]]
    ) -> HealthCheck:
        start = time.perf_counter()
        try:
            async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                await check()
        except Exception:
            # /health is public, so the reason goes to the logs only.
            logger.warning("Health check failed", extra={"check": name}, exc_info=True)
            return HealthCheck(status="error")
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return HealthCheck(status="ok", latency_ms=latency_ms)

    async def _ping_redis(self) -> None:
        await redis_db.client.ping()

    async def _find_worker(self) -> None:
        if not await heartbeat_service.count_running():
            raise RuntimeError("No worker is running")


health_service = HealthService()

__all__ = ["health_service"]
