import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from starlette.requests import ClientDisconnect

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import current_project, owned_project
from api.v1.models import Project
from api.v1.schemas.common import MAX_INTEGER, VersionNumber
from api.v1.schemas.dataset import (
    DatasetEdit,
    DatasetEdited,
    DatasetListed,
    DatasetName,
    DatasetOut,
    DatasetUpdate,
    DatasetUploaded,
    DatasetVersionOut,
    InvalidFileResponse,
    InvalidRowOut,
    TestCaseOut,
    TestCasePage,
)
from api.v1.services.case_file import Case, CaseFile, CaseFormat, Delimiter
from api.v1.services.dataset import (
    CaseEdits,
    CaseUpload,
    SavedVersion,
    dataset_service,
)
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}/datasets", tags=["Datasets"])

# FastAPI can't see that a route reads the request itself.
TAKES_FILE: dict[str, Any] = {
    "status_code": 201,
    "responses": {400: {"model": InvalidFileResponse, "description": "Invalid file"}},
    "openapi_extra": {
        "requestBody": {
            "required": True,
            "description": "The file itself, as UTF-8 text. At most 10 MB and 10,000 "
            "rows.",
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        }
    },
}


async def _content(request: Request) -> AsyncIterator[bytes]:
    try:
        async for chunk in request.stream():
            yield chunk
    except ClientDisconnect:
        raise APIError(400, "upload_interrupted") from None


def _sent_file(
    request: Request,
    format: Annotated[CaseFormat, Query()],
    skip_invalid: Annotated[
        bool,
        Query(
            alias="skipInvalid",
            description="Save the valid rows even if others are invalid.",
        ),
    ] = False,
    delimiter: Annotated[
        Delimiter | None,
        Query(
            description="What separates the cells of a CSV file. Left out, it's "
            "worked out from the first rows."
        ),
    ] = None,
) -> CaseUpload:
    if request.headers.get("content-type", "").lower().startswith("multipart/"):
        # The form's own lines would be read as test cases.
        raise APIError(
            415,
            "unsupported_media_type",
            "Send the file itself as the body, and not inside a form",
        )
    request.state.has_own_body_limit = True
    return CaseUpload(_content(request), format, delimiter, skip_invalid)


def _to_version_out(saved: SavedVersion) -> DatasetVersionOut:
    return DatasetVersionOut(
        id=saved.version.id,
        number=saved.version.number,
        case_count=saved.case_count,
        created_at=saved.version.created_at,
    )


def _to_uploaded(saved: SavedVersion, file: CaseFile) -> DatasetUploaded:
    return DatasetUploaded(
        dataset=DatasetOut.model_validate(saved.dataset),
        version=_to_version_out(saved),
        invalid_rows=[InvalidRowOut.model_validate(row) for row in file.invalid_rows],
        invalid_count=file.invalid_count,
    )


@router.get("", summary="List a project's datasets")
async def list_datasets(
    project: Project = Depends(current_project), session: AppSession = Depends(get_db)
) -> SuccessResponse[list[DatasetListed]]:
    datasets = await dataset_service.list_all(session, project.id)
    return success_response(
        "Datasets found",
        [
            DatasetListed(
                **DatasetOut.model_validate(saved.dataset).model_dump(),
                last_version=_to_version_out(saved),
            )
            for saved in datasets
        ],
    )


@router.post("", summary="Upload test cases as a new dataset", **TAKES_FILE)
async def upload_dataset(
    name: Annotated[DatasetName, Query()],
    project: Project = Depends(current_project),
    upload: CaseUpload = Depends(_sent_file),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[DatasetUploaded]:
    """
    Send the file as the request's body.

    - **CSV:** the first row names the columns. `expected` holds the right answer,
      and may be empty or left out. Each other column is an input for the prompt.
    - **JSONL:** each line is `{"input": {...}, "expected": ...}`, and `expected`
      may be left out.
    """
    saved, file = await dataset_service.upload(session, project.id, name, upload)
    return success_response("Dataset uploaded", _to_uploaded(saved, file))


@router.patch("/{dataset_id}", summary="Rename a dataset")
async def rename_dataset(
    dataset_id: uuid.UUID,
    body: DatasetUpdate,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[DatasetOut]:
    dataset = await dataset_service.rename(session, project.id, dataset_id, body.name)
    return success_response("Dataset renamed", DatasetOut.model_validate(dataset))


@router.delete("/{dataset_id}", summary="Delete a dataset and its versions")
async def remove_dataset(
    dataset_id: uuid.UUID,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    """Refused once a run has used it, because its results need the cases."""
    await dataset_service.remove(session, project.id, dataset_id)
    return success_response("Dataset deleted", None)


@router.get("/{dataset_id}/versions", summary="List a dataset's versions, newest first")
async def list_dataset_versions(
    dataset_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[list[DatasetVersionOut]]:
    versions = await dataset_service.list_versions(session, project.id, dataset_id)
    return success_response("Versions found", [_to_version_out(v) for v in versions])


@router.post(
    "/{dataset_id}/versions", summary="Upload a dataset's next version", **TAKES_FILE
)
async def upload_dataset_version(
    dataset_id: uuid.UUID,
    project: Project = Depends(current_project),
    upload: CaseUpload = Depends(_sent_file),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[DatasetUploaded]:
    """
    The new version has the file's cases and none of the last one's. Send the file
    as for a new dataset.
    """
    saved, file = await dataset_service.upload_version(
        session, project.id, dataset_id, upload
    )
    return success_response("Version uploaded", _to_uploaded(saved, file))


@router.post(
    "/{dataset_id}/edits",
    status_code=201,
    summary="Add, change, or remove cases in a new version",
)
async def edit_dataset(
    dataset_id: uuid.UUID,
    body: DatasetEdit,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[DatasetEdited]:
    """
    Versions never change, so this saves the next one. It answers 409
    `version_outdated` if the dataset has a newer version than `baseVersion`, and
    422 `invalid_edits` with each edit that's wrong.
    """
    saved = await dataset_service.edit(
        session,
        project.id,
        dataset_id,
        body.base_version,
        CaseEdits(
            add=[Case(case.input, case.expected) for case in body.add],
            change=[(case.id, Case(case.input, case.expected)) for case in body.change],
            remove=body.remove,
        ),
    )
    return success_response(
        "Version saved",
        DatasetEdited(
            dataset=DatasetOut.model_validate(saved.dataset),
            version=_to_version_out(saved),
        ),
    )


@router.get("/{dataset_id}/versions/{number}/cases", summary="List a version's cases")
async def list_test_cases(
    dataset_id: uuid.UUID,
    number: VersionNumber,
    start: Annotated[
        int, Query(ge=0, le=MAX_INTEGER, description="The first position to return.")
    ] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[TestCasePage]:
    # One more than asked for, to see whether there's another page.
    cases = await dataset_service.list_cases(
        session, project.id, dataset_id, number, start=start, limit=limit + 1
    )
    return success_response(
        "Cases found",
        TestCasePage(
            cases=[TestCaseOut.model_validate(case) for case in cases[:limit]],
            next_start=cases[limit].position if len(cases) > limit else None,
        ),
    )
