import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from api.v1.utils.config import config
from api.v1.utils.logger import get_logger

logger = get_logger("database")

# Options that hosted providers put in their URLs but asyncpg rejects.
_LIBPQ_ONLY_PARAMS = {"channel_binding", "gssencmode", "target_session_attrs"}


def database_url(raw: str | None = None) -> URL:
    """
    Return ``DATABASE_URL`` in the form asyncpg needs, so a provider's URL can
    be pasted as it is: the driver is set, ``sslmode`` becomes ``ssl``, and
    libpq-only options are dropped.
    """
    url = make_url(raw or config.DATABASE_URL)
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+asyncpg")

    query = dict(url.query)
    if "sslmode" in query:
        query.setdefault("ssl", query.pop("sslmode"))
    for name in _LIBPQ_ONLY_PARAMS:
        query.pop(name, None)
    return url.set(query=query)


def connect_args() -> dict[str, Any]:
    """
    Return the driver options. Behind PgBouncer in transaction mode, a prepared
    statement can land on another server connection, so names are made unique
    and the caches are switched off.
    """
    if not config.DATABASE_PGBOUNCER:
        return {}
    return {
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid.uuid4()}__",
        "prepared_statement_cache_size": 0,
        "statement_cache_size": 0,
    }


class AppSession(AsyncSession):
    """
    A session that can run callbacks once its changes are saved, such as
    telling a worker about a new job. They're dropped if the changes are.

    Only ``commit()`` runs them, not ``async with session.begin()``. A callback
    must handle its own errors, because by then the commit has succeeded.
    """

    _CALLBACKS = "after_commit"

    def after_commit(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Run a callback after the next commit, once however often it's added."""
        self.info.setdefault(self._CALLBACKS, {})[callback] = None

    async def commit(self) -> None:
        await super().commit()
        for callback in self.info.pop(self._CALLBACKS, {}):
            await callback()

    async def rollback(self) -> None:
        self.info.pop(self._CALLBACKS, None)
        await super().rollback()

    async def close(self) -> None:
        self.info.pop(self._CALLBACKS, None)
        await super().close()


class PostgresDB:
    """Owns the engine, its connection pool, and the session factory."""

    def __init__(self) -> None:
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AppSession] | None = None

    async def connect(
        self,
        *,
        pool_size: int = config.DATABASE_POOL_SIZE,
        max_overflow: int = config.DATABASE_MAX_OVERFLOW,
    ) -> None:
        """Open the pool, and fail at startup if the server can't be reached."""
        url = database_url()
        self._engine = create_async_engine(
            url,
            connect_args=connect_args(),
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=config.DATABASE_POOL_TIMEOUT_SECONDS,
            pool_recycle=config.DATABASE_POOL_RECYCLE_SECONDS,
            pool_pre_ping=True,
            echo=config.DATABASE_ECHO,
            # Errors are logged, and the values can be prompts or model answers.
            hide_parameters=True,
        )
        self._session_factory = async_sessionmaker(
            bind=self._engine,
            class_=AppSession,
            expire_on_commit=False,
            autoflush=False,
        )
        try:
            async with self._engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        except Exception:
            logger.exception("PostgreSQL connection failed")
            await self.disconnect()
            raise
        logger.info("PostgreSQL connected", extra={"database": url.database})

    async def disconnect(self) -> None:
        """Close every pooled connection. Does nothing if never connected."""
        if self._engine is None:
            return
        await self._engine.dispose()
        self._engine = None
        self._session_factory = None
        logger.info("PostgreSQL disconnected")

    def get_engine(self) -> AsyncEngine:
        if self._engine is None:
            raise RuntimeError("Call `await db.connect()` before using the database")
        return self._engine

    def session(self) -> AppSession:
        """Return a new session, to use as an async context manager."""
        if self._session_factory is None:
            raise RuntimeError("Call `await db.connect()` before using the database")
        return self._session_factory()


db = PostgresDB()


async def get_db() -> AsyncIterator[AppSession]:
    """
    Yield a session for one request, rolled back if the request raises.
    Services commit when their unit of work succeeds.
    """
    async with db.session() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
