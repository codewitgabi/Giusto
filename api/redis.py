from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from api.v1.utils.config import config
from api.v1.utils.logger import get_logger

logger = get_logger("redis")


class RedisDB:
    """
    Owns the Redis client and its connection pool.

    Redis only carries messages: anything that must survive is in PostgreSQL.
    The API can therefore start, and serve most requests, while Redis is down.
    """

    def __init__(self) -> None:
        self._client: Redis | None = None

    def open(self) -> None:
        """Create the client. It connects when it's first used."""
        self._client = Redis.from_url(
            config.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
            # By default a command is retried for up to a minute, which would
            # hold up requests and shutdowns while Redis is unresponsive.
            retry=Retry(NoBackoff(), 1),
        )

    async def close(self) -> None:
        """Close every connection. Does nothing if never opened."""
        if self._client is None:
            return
        await self._client.aclose()
        self._client = None
        logger.info("Redis closed")

    @property
    def client(self) -> Redis:
        if self._client is None:
            raise RuntimeError("Call `redis_db.open()` before using Redis")
        return self._client


redis_db = RedisDB()
