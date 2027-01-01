from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from starlette.requests import ClientDisconnect

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import current_project
from api.v1.models import Project
from api.v1.schemas.dataset import (
    DatasetName,
    DatasetOut,
    DatasetUploaded,
    DatasetVersionOut,
    InvalidFileResponse,
    InvalidRowOut,
)
from api.v1.services.case_file import CaseFormat, Delimiter
from api.v1.services.dataset import dataset_service
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}/datasets", tags=["Datasets"])

# FastAPI can't see that a route reads the request itself.
FILE_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "description": "The file itself, as UTF-8 text. At most 10 MB and 10,000 rows.",
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            }
        },
    }
}


async def _file(request: Request) -> AsyncIterator[bytes]:
    try:
        async for chunk in request.stream():
            yield chunk
    except ClientDisconnect:
        raise APIError(400, "upload_interrupted") from None


@router.post(
    "",
    status_code=201,
    summary="Upload test cases as a new dataset",
    responses={400: {"model": InvalidFileResponse, "description": "Invalid file"}},
    openapi_extra=FILE_BODY,
)
async def upload_dataset(
    request: Request,
    name: Annotated[DatasetName, Query()],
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
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[DatasetUploaded]:
    """
    Send the file as the request's body.

    - **CSV:** the first row names the columns. `expected` holds the right answer,
      and may be empty or left out. Each other column is an input for the prompt.
    - **JSONL:** each line is `{"input": {...}, "expected": ...}`, and `expected`
      may be left out.
    """
    if request.headers.get("content-type", "").lower().startswith("multipart/"):
        # The form's own lines would be read as test cases.
        raise APIError(
            415,
            "unsupported_media_type",
            "Send the file itself as the body, and not inside a form",
        )
    upload = await dataset_service.upload(
        session,
        project.id,
        name,
        format,
        _file(request),
        skip_invalid=skip_invalid,
        delimiter=delimiter,
    )
    return success_response(
        "Dataset uploaded",
        DatasetUploaded(
            dataset=DatasetOut.model_validate(upload.dataset),
            version=DatasetVersionOut(
                id=upload.version.id,
                number=upload.version.number,
                case_count=len(upload.file.cases),
                created_at=upload.version.created_at,
            ),
            invalid_rows=[
                InvalidRowOut.model_validate(row) for row in upload.file.invalid_rows
            ],
            invalid_count=upload.file.invalid_count,
        ),
    )
