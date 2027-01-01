import uuid
from typing import Any

from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import current_project, owned_project
from api.v1.models import Project, PromptVersion
from api.v1.schemas.common import VersionNumber
from api.v1.schemas.prompt import (
    PromptContentIn,
    PromptCreate,
    PromptCreated,
    PromptListed,
    PromptOut,
    PromptUpdate,
    PromptVersionListed,
    PromptVersionOut,
    PromptVersionSave,
    PromptVersionSaved,
)
from api.v1.services.prompt import PromptContent, prompt_service
from api.v1.services.prompt_template import find_variables
from api.v1.services.providers import Message, ModelSettings

router = APIRouter(prefix="/projects/{project_id}/prompts", tags=["Prompts"])


def _to_content(body: PromptContentIn) -> PromptContent:
    return PromptContent(
        messages=[Message(role=m.role, content=m.content) for m in body.messages],
        connection=body.connection,
        model=body.model,
        settings=ModelSettings(**body.settings.model_dump()),
    )


def _summary(version: PromptVersion) -> dict[str, Any]:
    return {
        "id": version.id,
        "number": version.number,
        "connection": version.provider,
        "model": version.model,
        "created_at": version.created_at,
    }


def _to_version_out(version: PromptVersion) -> PromptVersionOut:
    return PromptVersionOut(
        **_summary(version),
        messages=version.messages,
        settings=version.settings,
        variables=find_variables(message["content"] for message in version.messages),
    )


@router.get("", summary="List a project's prompts")
async def list_prompts(
    project: Project = Depends(current_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[PromptListed]]:
    prompts = await prompt_service.list_all(session, project.id)
    return success_response(
        "Prompts found",
        [
            PromptListed(
                **PromptOut.model_validate(prompt).model_dump(),
                last_version=PromptVersionListed(**_summary(version)),
            )
            for prompt, version in prompts
        ],
    )


@router.post("", status_code=201, summary="Create a prompt with its first version")
async def create_prompt(
    body: PromptCreate,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[PromptCreated]:
    """
    It answers 422 `unsupported_setting` if the model is known not to accept one of
    the settings.
    """
    prompt, version = await prompt_service.create(
        session, project.id, body.name, _to_content(body)
    )
    return success_response(
        "Prompt created",
        PromptCreated(
            prompt=PromptOut.model_validate(prompt), version=_to_version_out(version)
        ),
    )


@router.patch("/{prompt_id}", summary="Rename a prompt")
async def rename_prompt(
    prompt_id: uuid.UUID,
    body: PromptUpdate,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[PromptOut]:
    prompt = await prompt_service.rename(session, project.id, prompt_id, body.name)
    return success_response("Prompt renamed", PromptOut.model_validate(prompt))


@router.delete("/{prompt_id}", summary="Delete a prompt and its versions")
async def remove_prompt(
    prompt_id: uuid.UUID,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    """Refused once a run has used it, because its results refer to it."""
    await prompt_service.remove(session, project.id, prompt_id)
    return success_response("Prompt deleted", None)


@router.get("/{prompt_id}/versions", summary="List a prompt's versions, newest first")
async def list_prompt_versions(
    prompt_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[list[PromptVersionListed]]:
    versions = await prompt_service.list_versions(session, project.id, prompt_id)
    return success_response(
        "Versions found", [PromptVersionListed(**_summary(v)) for v in versions]
    )


@router.post("/{prompt_id}/versions", summary="Save a prompt's next version")
async def save_prompt_version(
    prompt_id: uuid.UUID,
    body: PromptVersionSave,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[PromptVersionSaved]:
    """
    Send the whole version, as versions never change. It answers 409
    `version_outdated` if the prompt has a newer version than `baseVersion`.
    """
    version, is_new = await prompt_service.save_version(
        session, project.id, prompt_id, body.base_version, _to_content(body)
    )
    return success_response(
        "Version saved" if is_new else "Nothing changed",
        PromptVersionSaved(version=_to_version_out(version), is_new=is_new),
    )


@router.get("/{prompt_id}/versions/{number}", summary="Get a version of a prompt")
async def get_prompt_version(
    prompt_id: uuid.UUID,
    number: VersionNumber,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[PromptVersionOut]:
    version = await prompt_service.get_version(session, project.id, prompt_id, number)
    return success_response("Version found", _to_version_out(version))
