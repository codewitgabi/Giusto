import base64
from typing import Any, Literal, Self

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    """Settings from the environment, then ``.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        # A startup error must not print the secrets it was given.
        hide_input_in_errors=True,
    )

    ENVIRONMENT: Literal["development", "test", "production"] = "development"
    PORT: int = 5001
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    DATABASE_URL: str
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 10
    DATABASE_POOL_TIMEOUT_SECONDS: int = 30
    DATABASE_POOL_RECYCLE_SECONDS: int = 1800
    DATABASE_ECHO: bool = False
    # True when DATABASE_URL points at PgBouncer in transaction mode, such as
    # Neon's "-pooler" host.
    DATABASE_PGBOUNCER: bool = False

    REDIS_URL: str = "redis://127.0.0.1:6379/0"

    # Jobs one worker runs at the same time. A busy worker can open twice as many
    # database connections, plus a few.
    WORKER_CONCURRENCY: int = 20
    # How long a job stays with a worker that has stopped responding.
    JOB_LEASE_SECONDS: int = 30
    # How long a worker that's shutting down waits for its jobs to finish.
    WORKER_SHUTDOWN_SECONDS: int = 20

    # Lets anyone create an account. Otherwise use scripts/create_user.py.
    ALLOW_SIGN_UP: bool = False
    # Browsers send the session cookie over HTTPS only, or to localhost. Safari
    # leaves out localhost, so turn this off to develop with it.
    SESSION_COOKIE_SECURE: bool = True

    # Comma-separated keys for encrypting what people save, such as their provider
    # keys. Each is 32 random bytes in base64. The first encrypts, all decrypt.
    ENCRYPTION_KEYS: SecretStr = SecretStr("")

    # Lets custom connections reach private networks and use plain HTTP, as a model on
    # your own machine needs. Anyone with an account could then reach them too.
    ALLOW_PRIVATE_ADDRESSES: bool = False

    # Comma-separated addresses of the proxies in front of the API. Only they are
    # trusted to say who a visitor is, which limiting sign-ins depends on.
    FORWARDED_ALLOW_IPS: str = "127.0.0.1,::1"

    # Comma-separated origins allowed to call the API from a browser.
    ALLOWED_ORIGINS: str = "http://localhost:3000"

    @model_validator(mode="before")
    @classmethod
    def blank_values_are_unset(cls, data: Any) -> Any:
        """Let ``KEY=`` in .env mean "use the default"."""
        if not isinstance(data, dict):
            return data
        return {
            key: value
            for key, value in data.items()
            if not (isinstance(value, str) and not value.strip())
        }

    @model_validator(mode="after")
    def origins_are_named(self) -> Self:
        if "*" in self.allowed_origins:
            raise ValueError("ALLOWED_ORIGINS must name each origin, not use *")
        return self

    @model_validator(mode="after")
    def encryption_keys_are_valid(self) -> Self:
        try:
            lengths = {len(key) for key in self.encryption_keys}
        except ValueError:
            lengths = {0}
        if lengths - {32}:
            raise ValueError("ENCRYPTION_KEYS must each be 32 bytes in base64")
        return self

    @property
    def encryption_keys(self) -> list[bytes]:
        return [
            base64.b64decode(key.strip(), validate=True)
            for key in self.ENCRYPTION_KEYS.get_secret_value().split(",")
            if key.strip()
        ]

    @property
    def allowed_origins(self) -> list[str]:
        return [
            origin.strip().rstrip("/")
            for origin in self.ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]


config = Config()
