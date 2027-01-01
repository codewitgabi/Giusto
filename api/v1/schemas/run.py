import uuid
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from api.response import ErrorResponse, FieldError
from api.v1.models import OutputBasis, RunStatus
from api.v1.schemas.common import MAX_INTEGER, CamelModel, Money, UTCDateTime

PositiveUsd = Annotated[
    Decimal, Field(gt=0, le=1_000_000, decimal_places=6, examples=["2.50"])
]


class RunProgress(CamelModel):
    status: RunStatus
    # True once nothing more will change. Clients should then stop listening.
    finished: bool
    # Answers the run needs: cases x versions x repeats.
    total: int
    # Answers saved so far, including the failed ones.
    completed: int
    failed: int
    actual_cost_usd: Money


class RunWarning(StrEnum):
    # A run with fewer than 50 can never say that a version is ready to ship.
    TOO_FEW_CASES = "too_few_cases"
    CAP_BELOW_EXPECTED_COST = "cap_below_expected_cost"


class RunCreate(CamelModel):
    # A misspelled limit would otherwise be dropped without a word.
    model_config = ConfigDict(extra="forbid")

    dataset_version_id: uuid.UUID
    current_version_id: Annotated[
        uuid.UUID, Field(description="The prompt version in use now.")
    ]
    new_version_id: Annotated[
        uuid.UUID,
        Field(
            description="The prompt version to compare with it. It can be the same "
            "one, which shows how much answers vary by chance."
        ),
    ]
    repeats: Annotated[
        Literal[1, 3, 5, 7, 9],
        Field(
            description="How often each version answers each case. It's odd, so a "
            "pass or fail can't end in a tie."
        ),
    ] = 3
    parallel_calls: Annotated[
        int, Field(ge=1, le=50, description="The most calls at the same time.")
    ] = 20
    max_average_cost_usd: (
        Annotated[
            PositiveUsd,
            Field(
                description="The most an answer of the new version may cost on average."
            ),
        ]
        | None
    ) = None
    max_p95_latency_ms: (
        Annotated[
            int,
            Field(
                ge=1,
                le=MAX_INTEGER,
                description="The time within which 95% of the new version's answers must "
                "arrive.",
            ),
        ]
        | None
    ) = None
    spending_cap_usd: (
        Annotated[
            PositiveUsd,
            Field(
                description="The run stops when it has cost this much. Left out, it's "
                "twice the expected cost."
            ),
        ]
        | None
    ) = None


class RunVersionOut(CamelModel):
    prompt_id: uuid.UUID
    prompt_name: str
    prompt_version_id: uuid.UUID
    number: int
    connection: str
    model: str
    estimated_input_tokens: int
    estimated_output_tokens: int
    output_basis: Annotated[
        OutputBasis,
        Field(
            description="Whether the length of the answers comes from the prompt "
            "version's past ones, or is a guess because it has none."
        ),
    ]
    estimated_cost_usd: Money
    highest_cost_usd: Annotated[
        Money | None,
        Field(
            description="About what it costs if every answer is as long as the prompt "
            "allows. Null if the prompt sets no limit."
        ),
    ]


class RunOut(CamelModel):
    id: uuid.UUID
    status: RunStatus
    dataset_id: uuid.UUID
    dataset_name: str
    dataset_version_id: uuid.UUID
    dataset_number: int
    case_count: int
    repeats: int
    parallel_calls: int
    max_average_cost_usd: Money | None
    max_p95_latency_ms: int | None
    spending_cap_usd: Money
    estimated_cost_usd: Money
    actual_cost_usd: Money
    current: RunVersionOut
    new: RunVersionOut
    warnings: list[RunWarning]
    created_at: UTCDateTime
    started_at: UTCDateTime | None
    finished_at: UTCDateTime | None


class RunPage(CamelModel):
    runs: list[RunOut]
    next_before: Annotated[
        str | None,
        Field(description="Send it as `before` for the next page. Null at the end."),
    ]


def _make_optional(schema: dict[str, Any]) -> None:
    """Some of the fields come only with some problems, and are never null."""
    for name in ("variable", "case_count", "first_positions"):
        details = schema["properties"][name]
        details.pop("default", None)
        details.update(details.pop("anyOf")[0])
    schema["required"] = ["field", "message", "type"]


class RunProblemOut(FieldError):
    model_config = ConfigDict(json_schema_extra=_make_optional)

    variable: str | None = None
    case_count: int | None = None
    # Of the cases, counting from 0.
    first_positions: list[int] | None = None


class InvalidRunResponse(ErrorResponse):
    """
    The error is `invalid_run`, with each thing that keeps the run from starting, or
    `validation_failed`, with each field that isn't valid.
    """

    errors: list[RunProblemOut]
