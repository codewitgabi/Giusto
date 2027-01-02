import uuid

from fastapi import APIRouter, Depends

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import current_project, owned_project
from api.v1.models import Project, ScorerVersion
from api.v1.schemas.common import VersionNumber
from api.v1.schemas.scorer import (
    ScoreOut,
    ScorerCreate,
    ScorerCreated,
    ScorerListed,
    ScorerOut,
    ScorerTry,
    ScorerUpdate,
    ScorerVersionListed,
    ScorerVersionOut,
    ScorerVersionSave,
    ScorerVersionSaved,
)
from api.v1.services.checks import ScoringError
from api.v1.services.scorer import scorer_service

router = APIRouter(prefix="/projects/{project_id}/scorers", tags=["Scorers"])


def _to_version_out(version: ScorerVersion) -> ScorerVersionOut:
    return ScorerVersionOut(
        id=version.id,
        number=version.number,
        config={"kind": version.kind, **version.config},
        created_at=version.created_at,
    )


@router.get("", summary="List a project's scorers")
async def list_scorers(
    project: Project = Depends(current_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[ScorerListed]]:
    scorers = await scorer_service.list_all(session, project.id)
    return success_response(
        "Scorers found",
        [
            ScorerListed(
                **ScorerOut.model_validate(scorer).model_dump(),
                last_version=ScorerVersionListed.model_validate(version),
            )
            for scorer, version in scorers
        ],
    )


@router.post("", status_code=201, summary="Create a scorer with its first version")
async def create_scorer(
    body: ScorerCreate,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ScorerCreated]:
    """It answers 422 `invalid_scorer` if its pattern or schema can't be used."""
    scorer, version = await scorer_service.create(
        session, project.id, body.name, body.config
    )
    return success_response(
        "Scorer created",
        ScorerCreated(
            scorer=ScorerOut.model_validate(scorer), version=_to_version_out(version)
        ),
    )


@router.post("/try", summary="Score an example answer, without saving anything")
async def try_scorer(
    body: ScorerTry, project: Project = Depends(current_project)
) -> SuccessResponse[ScoreOut]:
    try:
        scored = await scorer_service.try_out(body.config, body.answer, body.expected)
    except ScoringError as error:
        return success_response("No score", ScoreOut(error=error.code))
    return success_response(
        "Answer scored", ScoreOut(value=scored.value, reason=scored.reason)
    )


@router.patch("/{scorer_id}", summary="Rename a scorer")
async def rename_scorer(
    scorer_id: uuid.UUID,
    body: ScorerUpdate,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ScorerOut]:
    scorer = await scorer_service.rename(session, project.id, scorer_id, body.name)
    return success_response("Scorer renamed", ScorerOut.model_validate(scorer))


@router.delete("/{scorer_id}", summary="Delete a scorer and its versions")
async def remove_scorer(
    scorer_id: uuid.UUID,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    """Refused once a run has used it, because its scores refer to it."""
    await scorer_service.remove(session, project.id, scorer_id)
    return success_response("Scorer deleted", None)


@router.get("/{scorer_id}/versions", summary="List a scorer's versions, newest first")
async def list_scorer_versions(
    scorer_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[list[ScorerVersionListed]]:
    versions = await scorer_service.list_versions(session, project.id, scorer_id)
    return success_response(
        "Versions found", [ScorerVersionListed.model_validate(v) for v in versions]
    )


@router.post("/{scorer_id}/versions", summary="Save a scorer's next version")
async def save_scorer_version(
    scorer_id: uuid.UUID,
    body: ScorerVersionSave,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ScorerVersionSaved]:
    """
    Send the whole config, as versions never change. It answers 409
    `version_outdated` if the scorer has a newer version than `baseVersion`.
    """
    version, is_new = await scorer_service.save_version(
        session, project.id, scorer_id, body.base_version, body.config
    )
    return success_response(
        "Version saved" if is_new else "Nothing changed",
        ScorerVersionSaved(version=_to_version_out(version), is_new=is_new),
    )


@router.get("/{scorer_id}/versions/{number}", summary="Get a version of a scorer")
async def get_scorer_version(
    scorer_id: uuid.UUID,
    number: VersionNumber,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[ScorerVersionOut]:
    version = await scorer_service.get_version(session, project.id, scorer_id, number)
    return success_response("Version found", _to_version_out(version))
