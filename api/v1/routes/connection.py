from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import owned_project
from api.v1.models import Connection, Project
from api.v1.schemas.connection import ConnectionName, ConnectionOut, ConnectionSave
from api.v1.services.connection import connection_service
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}/connections", tags=["Connections"])


def _to_out(saved: Connection) -> ConnectionOut:
    return ConnectionOut(
        name=saved.name,
        provider=saved.provider,
        base_url=saved.base_url,
        has_key=saved.encrypted_key is not None,
        saved_at=saved.updated_at,
    )


@router.get("", summary="List a project's connections to model providers")
async def list_connections(
    project: Project = Depends(owned_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ConnectionOut]]:
    connections = await connection_service.list_all(session, project.id)
    return success_response("Connections found", [_to_out(c) for c in connections])


@router.put("/{name}", summary="Save or replace a connection")
async def save_connection(
    name: ConnectionName,
    body: ConnectionSave,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ConnectionOut]:
    """
    This replaces the whole connection, so always send the key. It's encrypted,
    and can't be read back. It's refused only if the provider says it's wrong: if
    the provider can't be reached or doesn't say, it's saved.
    """
    saved = await connection_service.save(
        session,
        project.id,
        name,
        body.provider,
        key=body.key.get_secret_value() if body.key else None,
        base_url=body.base_url,
    )
    return success_response("Connection saved", _to_out(saved))


@router.delete("/{name}", summary="Remove a connection")
async def remove_connection(
    name: ConnectionName,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    if not await connection_service.remove(session, project.id, name):
        raise APIError(404, "not_found")
    return success_response("Connection removed", None)
