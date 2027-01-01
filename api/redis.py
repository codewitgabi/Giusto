from typing import Any

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from api.v1.utils.config import config
from api.v1.utils.logger import get_logger

logger = get_logger("redis")

MAX_LISTENERS = 50


class RedisDB:
    """
    Owns the Redis client and its connection pool.

    Redis only carries messages: anything that must survive is in PostgreSQL.
    The API can therefore start, and serve most requests, while Redis is down.
    """

    def __init__(self) -> None:
        self._client: Redis | None = None
        self._listener: Redis | None = None

    def open(self) -> None:
        """Create the clients. They connect when they're first used."""
        self._client = self._create_client()
        self._listener = self._create_client(max_connections=MAX_LISTENERS)

    @staticmethod
    def _create_client(**options: Any) -> Redis:
        return Redis.from_url(
            config.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
            # By default a command is retried for up to a minute, which would
            # hold up requests and shutdowns while Redis is unresponsive.
            retry=Retry(NoBackoff(), 1),
            **options,
        )

    async def close(self) -> None:
        """Close every connection. Does nothing if never opened."""
        if self._client is None or self._listener is None:
            return
        await self._listener.aclose()
        await self._client.aclose()
        self._client = self._listener = None
        logger.info("Redis closed")

    @property
    def client(self) -> Redis:
        if self._client is None:
            raise RuntimeError("Call `redis_db.open()` before using Redis")
        return self._client

    @property
    def listener(self) -> Redis:
        """
        The client for subscriptions. Each one keeps a connection for as long
        as it lasts, so they have a pool of their own: when it's full, a new
        subscription fails but ordinary commands still work.
        """
        if self._listener is None:
            raise RuntimeError("Call `redis_db.open()` before using Redis")
        return self._listener


redis_db = RedisDB()
