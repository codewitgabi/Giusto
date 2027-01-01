"""
The worker process: runs background jobs, apart from the API but with the same
code, settings, and database. Start as many as needed with::

    uv run python worker.py

It takes no jobs yet; for now it only reports that it's running.
"""

import asyncio
import os
import signal
import socket
import uuid

from redis.exceptions import RedisError

from api.database import db
from api.redis import redis_db
from api.v1.services.heartbeat import HEARTBEAT_SECONDS, heartbeat_service
from api.v1.utils.config import config
from api.v1.utils.logger import get_logger, setup_logger

logger = get_logger("worker")


class Worker:
    """Runs until ``stop()`` is called."""

    def __init__(self) -> None:
        # The random part keeps ids unique when containers reuse a name and pid.
        self.id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._stopping = asyncio.Event()

    def stop(self) -> None:
        self._stopping.set()

    async def run(self) -> None:
        """Connect, work until stopped, and clean up. Raises if it can't connect."""
        redis_db.open()
        try:
            await db.connect()
            await redis_db.client.ping()
            logger.info("Worker started", extra={"worker_id": self.id})
            await self._send_heartbeats()
            await self._say_goodbye()
        finally:
            await redis_db.close()
            await db.disconnect()
        logger.info("Worker stopped", extra={"worker_id": self.id})

    async def _send_heartbeats(self) -> None:
        while not self._stopping.is_set():
            try:
                await heartbeat_service.beat(self.id)
            except (RedisError, OSError):
                # Redis may come back, so keep going.
                logger.warning("Heartbeat failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), HEARTBEAT_SECONDS)
            except TimeoutError:
                pass

    async def _say_goodbye(self) -> None:
        try:
            await heartbeat_service.remove(self.id)
        except (RedisError, OSError):
            logger.warning("Couldn't remove the heartbeat; it will expire")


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
