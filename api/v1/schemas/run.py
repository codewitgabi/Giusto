import uuid
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from api.response import ErrorResponse, FieldError
from api.v1.models import OutputBasis, RunStatus, RunStopReason, StopReason
from api.v1.schemas.common import MAX_INTEGER, CamelModel, Money, UTCDateTime

PositiveUsd = Annotated[
    Decimal, Field(gt=0, le=1_000_000, decimal_places=6, examples=["2.50"])
]


class RunProgress(CamelModel):
    status: RunStatus
    cancelling: Annotated[
        bool,
        Field(
            description="Someone cancelled it, and the calls underway are still being "
            "saved."
        ),
    ]
    # True once nothing more will change, unless someone resumes the run. Clients should then stop listening.
    finished: bool
    # Why it ended without every answer, if it did.
    stop_reason: RunStopReason | None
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
    # A connection leads somewhere else than in the run that this one repeats, so the
    # answers of the two can differ for that reason alone.
    CONNECTION_CHANGED = "connection_changed"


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
    reuse_answers: Annotated[
        bool,
        Field(
            description="Use the project's answers to the same calls from the last 7 "
            "days, instead of buying them again."
        ),
    ] = True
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
    estimated_reused_answers: Annotated[
        int,
        Field(
            description="How many answers the project was expected to have already. The "
            "rest of the estimate is for the others."
        ),
    ]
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
    repeated_from_id: Annotated[
        uuid.UUID | None,
        Field(description="The run that this one repeats, which can be deleted since."),
    ]
    status: RunStatus
    cancelling: Annotated[
        bool,
        Field(
            description="Someone cancelled it, and the calls underway are still being "
            "saved."
        ),
    ]
    stop_reason: Annotated[
        RunStopReason | None,
        Field(description="Why a failed run ended before it had every answer."),
    ]
    dataset_id: uuid.UUID
    dataset_name: str
    dataset_version_id: uuid.UUID
    dataset_number: int
    case_count: int
    repeats: int
    parallel_calls: int
    reuse_answers: bool
    max_average_cost_usd: Money | None
    max_p95_latency_ms: int | None
    spending_cap_usd: Money
    estimated_cost_usd: Money
    actual_cost_usd: Money
    unreported_cost_usd: Annotated[
        Money,
        Field(
            description="An estimate of what was probably paid besides, such as for "
            "calls that timed out. It counts towards the cap."
        ),
    ]
    current: RunVersionOut
    new: RunVersionOut
    warnings: list[RunWarning]
    created_at: UTCDateTime
    started_at: UTCDateTime | None
    finished_at: UTCDateTime | None


class RunRepeat(CamelModel):
    model_config = ConfigDict(extra="forbid")

    reuse_answers: Annotated[
        bool,
        Field(
            description="Use the project's answers to the same calls from the last 7 "
            "days, which can be those of the run that's repeated."
        ),
    ] = False


class RunStart(CamelModel):
    model_config = ConfigDict(extra="forbid")

    confirmed_cost_usd: Annotated[
        Decimal,
        Field(
            ge=0,
            description="The run's `estimatedCostUsd`, as it was shown to whoever "
            "starts it.",
            examples=["1.25"],
        ),
    ]


class RemainingCostOut(CamelModel):
    answers: Annotated[
        int, Field(description="How many are missing, including the failed ones.")
    ]
    reused_answers: Annotated[
        int, Field(description="How many of them don't have to be bought again.")
    ]
    estimated_cost_usd: Money
    spending_cap_usd: Annotated[
        Money,
        Field(
            description="The cap for the whole run if you don't send another. One that "
            "you chose stays as it is."
        ),
    ]
    lowest_cap_usd: Annotated[
        Money,
        Field(
            description="What the run has cost so far plus what the rest is expected "
            "to. The cap can't be lower."
        ),
    ]


class RunResume(CamelModel):
    model_config = ConfigDict(extra="forbid")

    confirmed_cost_usd: Annotated[
        Decimal,
        Field(
            ge=0,
            description="The `estimatedCostUsd` of the rest, as it was shown to whoever "
            "resumes the run.",
            examples=["0.75"],
        ),
    ]
    spending_cap_usd: (
        Annotated[
            PositiveUsd,
            Field(
                description="A new cap for the whole run, including what it has cost "
                "so far."
            ),
        ]
        | None
    ) = None


class ResultOut(CamelModel):
    """Either an answer or an error. Show an answer as plain text."""

    id: uuid.UUID
    repeat: int
    reused: Annotated[
        bool,
        Field(
            description="Whether it comes from an earlier run. It keeps its cost and "
            "response time, but this run didn't pay for it."
        ),
    ]
    answer: str | None
    stop_reason: Annotated[
        StopReason | None,
        Field(description="`length` means that the answer is cut short."),
    ]
    error: Annotated[
        str | None,
        Field(description="The code of the last error, if no try got an answer."),
    ]
    model: Annotated[str | None, Field(description="The exact model that answered.")]
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Annotated[
        Money | None,
        Field(
            description="Null for an error, or if the service didn't say how many "
            "tokens it used."
        ),
    ]
    latency_ms: int | None


class CaseAnswersOut(CamelModel):
    case_id: uuid.UUID
    position: int
    input: dict[str, Any]
    expected: Any | None
    current: list[ResultOut]
    new: list[ResultOut]


class AnswerPage(CamelModel):
    cases: list[CaseAnswersOut]
    next_start: Annotated[
        int | None,
        Field(description="Send it as `start` for the next page. Null at the end."),
    ]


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
