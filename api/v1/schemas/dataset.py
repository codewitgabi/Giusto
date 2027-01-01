import uuid
from typing import Annotated, Any

from pydantic import ConfigDict, StringConstraints

from api.response import ErrorResponse
from api.v1.schemas.common import CamelModel, UTCDateTime
from api.v1.services.case_file import RowProblem

DatasetName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class DatasetOut(CamelModel):
    id: uuid.UUID
    name: str
    created_at: UTCDateTime


class DatasetVersionOut(CamelModel):
    id: uuid.UUID
    number: int
    case_count: int
    created_at: UTCDateTime


class InvalidRowOut(CamelModel):
    """A row's line in the file, and what's wrong with it."""

    line: int
    problem: RowProblem
    message: str


class DatasetUploaded(CamelModel):
    dataset: DatasetOut
    version: DatasetVersionOut
    # The rows that were skipped: the first 100, and how many there are.
    invalid_rows: list[InvalidRowOut]
    invalid_count: int


def _make_optional(schema: dict[str, Any]) -> None:
    schema["required"] = [
        name for name in schema["required"] if not name.startswith("invalid_")
    ]


class InvalidFileResponse(ErrorResponse):
    """
    The error is `invalid_rows`, with the first 100 of them and how many there are,
    or `unreadable_file`, with neither.
    """

    model_config = ConfigDict(json_schema_extra=_make_optional)

    invalid_rows: list[InvalidRowOut] | None = None
    invalid_count: int | None = None
