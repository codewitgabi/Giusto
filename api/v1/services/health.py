import asyncio
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.utils.logger import get_logger

logger = get_logger("health")

CHECK_TIMEOUT_SECONDS = 5


class HealthService:
    """Checks the things the API can't work without."""

    async def run_checks(self, session: AsyncSession) -> dict[str, Any]:
        """Run every check. ``status`` is ok or down."""
        checks = {"database": await self._check_database(session)}
        healthy = all(check["status"] == "ok" for check in checks.values())
        return {"status": "ok" if healthy else "down", "checks": checks}

    async def _check_database(self, session: AsyncSession) -> dict[str, Any]:
        start = time.perf_counter()
        try:
            async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                await session.execute(text("SELECT 1"))
        except Exception:
            # /health is public, so the reason goes to the logs only.
            logger.exception("Database health check failed")
            return {"status": "error"}
        return {
            "status": "ok",
            "latency_ms": round((time.perf_counter() - start) * 1000, 2),
        }


health_service = HealthService()

__all__ = ["health_service"]
