from typing import Literal

from api.v1.schemas.common import CamelModel


class HealthCheck(CamelModel):
    status: Literal["ok", "error"]
    # Null when the check failed.
    latency_ms: float | None = None


class HealthChecks(CamelModel):
    database: HealthCheck
    redis: HealthCheck
    worker: HealthCheck


class HealthReport(CamelModel):
    status: Literal["ok", "degraded", "down"]
    checks: HealthChecks
