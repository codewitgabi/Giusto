import uuid
from typing import Annotated, Any, Self

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from api.response import ErrorResponse
from api.v1.schemas.common import CamelModel, UTCDateTime
from api.v1.services.case_file import RowProblem

DatasetName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]

# The largest number the database's columns hold.
MAX_INTEGER = 2_147_483_647
VersionNumber = Annotated[int, Field(ge=1, le=MAX_INTEGER)]


class DatasetUpdate(CamelModel):
    name: DatasetName


class DatasetOut(CamelModel):
    id: uuid.UUID
    name: str
    created_at: UTCDateTime


class DatasetVersionOut(CamelModel):
    id: uuid.UUID
    number: int
    case_count: int
    created_at: UTCDateTime


class DatasetListed(DatasetOut):
    last_version: DatasetVersionOut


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


class TestCaseOut(CamelModel):
    # Stops pytest from collecting this as a test class.
    __test__ = False

    id: Annotated[
        uuid.UUID, Field(description="Only for this version: the next has new ids.")
    ]
    position: int
    input: dict[str, Any]
    expected: Any | None


class TestCasePage(CamelModel):
    __test__ = False

    cases: list[TestCaseOut]
    next_start: Annotated[
        int | None, Field(description="Where the next page starts, if there is one.")
    ]


class NewCase(CamelModel):
    # A misspelled `expected` would otherwise be dropped without a word.
    model_config = ConfigDict(extra="forbid")

    input: dict[str, Any]
    expected: Any | None = None


class ChangedCase(CamelModel):
    """Replaces the whole case."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    input: dict[str, Any]
    # Required, or leaving it out would drop the right answer without a word.
    expected: Annotated[
        Any | None, Field(description="Null if there's no known right answer.")
    ]


class DatasetEdit(CamelModel):
    model_config = ConfigDict(extra="forbid")

    base_version: Annotated[
        VersionNumber,
        Field(description="The last version, which the edits are made to."),
    ]
    add: Annotated[list[NewCase], Field(max_length=1000)] = []
    change: Annotated[list[ChangedCase], Field(max_length=1000)] = []
    remove: Annotated[
        list[uuid.UUID], Field(max_length=10_000, description="The cases' ids.")
    ] = []

    @model_validator(mode="after")
    def has_an_edit(self) -> Self:
        if not (self.add or self.change or self.remove):
            raise ValueError("Add, change, or remove at least one case")
        return self


class DatasetEdited(CamelModel):
    dataset: DatasetOut
    version: DatasetVersionOut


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
