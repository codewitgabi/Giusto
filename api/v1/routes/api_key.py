import uuid

from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import owned_project
from api.v1.models import Project
from api.v1.schemas.api_key import ApiKeyCreate, ApiKeyCreated, ApiKeyOut
from api.v1.services.api_key import api_key_service
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}/api-keys", tags=["API keys"])


@router.post("", status_code=201, summary="Create an API key")
async def create_api_key(
    body: ApiKeyCreate,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ApiKeyCreated]:
    """The whole key is only in this response, so save it now."""
    api_key, key = await api_key_service.create(session, project.id, body.name)
    saved = ApiKeyOut.model_validate(api_key)
    return success_response(
        "API key created", ApiKeyCreated(**saved.model_dump(), key=key)
    )


@router.get("", summary="List a project's API keys, newest first")
async def list_api_keys(
    project: Project = Depends(owned_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ApiKeyOut]]:
    keys = await api_key_service.list_all(session, project.id)
    return success_response(
        "API keys found", [ApiKeyOut.model_validate(key) for key in keys]
    )


@router.delete("/{api_key_id}", summary="Revoke an API key")
async def revoke_api_key(
    api_key_id: uuid.UUID,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    if not await api_key_service.revoke(session, project.id, api_key_id):
        raise APIError(404, "not_found")
    return success_response("API key revoked", None)
