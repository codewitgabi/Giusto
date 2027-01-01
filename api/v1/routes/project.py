from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import current_project, current_user, owned_project
from api.v1.models import Project, User
from api.v1.schemas.project import ProjectCreate, ProjectOut, ProjectUpdate
from api.v1.services.project import project_service

router = APIRouter(prefix="/projects", tags=["Projects"])


@router.post("", status_code=201, summary="Create a project")
async def create_project(
    body: ProjectCreate,
    user: User = Depends(current_user),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ProjectOut]:
    project = await project_service.create(session, user.id, body.name)
    return success_response("Project created", ProjectOut.model_validate(project))


@router.get("", summary="List your projects, newest first")
async def list_projects(
    user: User = Depends(current_user), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ProjectOut]]:
    projects = await project_service.list_owned(session, user.id)
    return success_response(
        "Projects found", [ProjectOut.model_validate(project) for project in projects]
    )


@router.get("/{project_id}", summary="Get a project")
async def get_project(
    project: Project = Depends(current_project),
) -> SuccessResponse[ProjectOut]:
    return success_response("Project found", ProjectOut.model_validate(project))


@router.patch("/{project_id}", summary="Rename a project")
async def update_project(
    body: ProjectUpdate,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ProjectOut]:
    project = await project_service.rename(session, project, body.name)
    return success_response("Project updated", ProjectOut.model_validate(project))
