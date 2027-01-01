from fastapi import APIRouter, Depends, Response, status

from api.database import AppSession, get_db
from api.v1.schemas.health import HealthReport
from api.v1.services.health import health_service

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    summary="Check that the API can serve requests",
    responses={503: {"model": HealthReport, "description": "The database is down"}},
)
async def get_health(
    response: Response, session: AppSession = Depends(get_db)
) -> HealthReport:
    report = await health_service.run_checks(session)
    if report.status == "down":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return report
