from typing import Any

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.database import get_db
from api.v1.services.health import health_service

router = APIRouter(tags=["Health"])


@router.get("/health", summary="Check that the API can serve requests")
async def health_check(
    response: Response, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    result = await health_service.run_checks(session)
    if result["status"] == "down":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result
