from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import owned_project
from api.v1.models import Project, Provider, ProviderKey
from api.v1.schemas.provider_key import ProviderKeyOut, ProviderKeySave
from api.v1.services.provider_key import provider_key_service
from api.v1.utils.exceptions import APIError

router = APIRouter(
    prefix="/projects/{project_id}/provider-keys", tags=["Provider keys"]
)


def _to_out(saved: ProviderKey) -> ProviderKeyOut:
    return ProviderKeyOut(provider=saved.provider, saved_at=saved.updated_at)


@router.get("", summary="List the providers a project has a key for")
async def list_provider_keys(
    project: Project = Depends(owned_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ProviderKeyOut]]:
    keys = await provider_key_service.list_all(session, project.id)
    return success_response("Provider keys found", [_to_out(key) for key in keys])


@router.put("/{provider}", summary="Save or replace a provider's key")
async def save_provider_key(
    provider: Provider,
    body: ProviderKeySave,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ProviderKeyOut]:
    """The key is encrypted, and can't be read back. It isn't checked yet."""
    saved = await provider_key_service.save(
        session, project.id, provider, body.key.get_secret_value()
    )
    return success_response("Provider key saved", _to_out(saved))


@router.delete("/{provider}", summary="Remove a provider's key")
async def remove_provider_key(
    provider: Provider,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    if not await provider_key_service.remove(session, project.id, provider):
        raise APIError(404, "not_found")
    return success_response("Provider key removed", None)
