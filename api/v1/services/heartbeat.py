import time

from api.redis import redis_db

HEARTBEAT_SECONDS = 10
# Three missed heartbeats, so one slow write doesn't make a worker look dead.
EXPIRES_AFTER_SECONDS = 30

_KEY = "giusto:workers"


class HeartbeatService:
    """Tracks which workers are running, as a sorted set of last-seen times."""

    async def beat(self, worker_id: str) -> None:
        """Record that a worker is running, and drop the ones that went silent."""
        now = time.time()
        async with redis_db.client.pipeline() as pipeline:
            pipeline.zadd(_KEY, {worker_id: now})
            pipeline.zremrangebyscore(_KEY, "-inf", now - EXPIRES_AFTER_SECONDS)
            await pipeline.execute()

    async def remove(self, worker_id: str) -> None:
        """Forget a worker that is shutting down."""
        await redis_db.client.zrem(_KEY, worker_id)

    async def count_running(self) -> int:
        return await redis_db.client.zcount(
            _KEY, time.time() - EXPIRES_AFTER_SECONDS, "+inf"
        )


heartbeat_service = HeartbeatService()

__all__ = ["heartbeat_service"]
