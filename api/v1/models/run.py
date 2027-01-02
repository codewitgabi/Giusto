import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    CreatedAtMixin,
    ProjectMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    project_link,
    text_enum,
)
from api.v1.models.connection import Provider

# One call can cost far less than a cent, so costs keep nine decimal places.
USD = Numeric(18, 9)
# Many long answers at the highest price a project can enter cost over a billion.
TOTAL_USD = Numeric(24, 9)


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunStopReason(StrEnum):
    """Why a run ended before it had every answer. Each fits in 20 characters."""

    SPENDING_CAP_REACHED = "spending_cap_reached"
    TOO_MANY_FAILURES = "too_many_failures"
    # It was removed, or leads to another provider or address.
    CONNECTION_CHANGED = "connection_changed"
    PRICE_MISSING = "price_missing"
    KEY_UNREADABLE = "key_unreadable"
    # The provider's answer to one call, which would be the same for all.
    KEY_REFUSED = "key_refused"
    OUT_OF_CREDIT = "out_of_credit"
    MODEL_NOT_FOUND = "model_not_found"
    UNSUPPORTED_SETTING = "unsupported_setting"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    # Something went wrong in Giusto itself, again and again.
    JOB_FAILED = "job_failed"


class StopReason(StrEnum):
    """Why a model stopped writing."""

    FINISHED = "finished"
    # It reached a limit on its length, so the answer is cut short.
    LENGTH = "length"
    # The model or its provider refused. The call still costs money.
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class OutputBasis(StrEnum):
    """Where an estimate takes the length of the answers from."""

    PAST_ANSWERS = "past_answers"
    GUESS = "guess"


class Run(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    """One comparison of versions on a dataset version."""

    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("dataset_version_id", "id"),
        project_link("dataset_version_id", "dataset_versions"),
        CheckConstraint("repeats > 0", name="repeats_positive"),
        CheckConstraint("tolerance >= 0", name="tolerance_not_negative"),
        CheckConstraint("parallel_calls > 0", name="parallel_calls_positive"),
        # Workers look for these all the time.
        Index("ix_runs_running", "id", postgresql_where=text("status = 'running'")),
    )

    dataset_version_id: Mapped[uuid.UUID]
    status: Mapped[RunStatus] = mapped_column(
        text_enum(RunStatus, name="status"), default=RunStatus.PENDING
    )
    # The job that carries it out, or did last. A worker with an older one has lost the
    # run. There's no foreign key, as a job is deleted once it's done.
    job_id: Mapped[uuid.UUID | None]
    # Someone cancelled it, and its worker still has to save the calls underway. Until
    # then it counts as running, so that no other worker starts on it.
    is_cancelling: Mapped[bool] = mapped_column(default=False)
    # Set if it ended without every answer.
    stop_reason: Mapped[RunStopReason | None] = mapped_column(
        text_enum(RunStopReason, name="stop_reason")
    )
    repeats: Mapped[int] = mapped_column(default=3)
    # The largest drop in the primary score that's still acceptable, in that
    # score's own units: 0.05 is 5 percentage points of a pass rate.
    tolerance: Mapped[Decimal] = mapped_column(Numeric(18, 9), default=Decimal("0.05"))
    parallel_calls: Mapped[int] = mapped_column(default=20)

    # Limits on the new version that the verdict checks: what an answer costs on
    # average, and how soon 95% of them arrive. Null means no limit.
    max_average_cost_usd: Mapped[Decimal | None] = mapped_column(USD)
    max_p95_latency_ms: Mapped[int | None]

    # The run stops when its costs reach the cap.
    spending_cap_usd: Mapped[Decimal] = mapped_column(TOTAL_USD)
    # Whether the cap follows from the expected cost, as no one chose another.
    has_default_cap: Mapped[bool] = mapped_column(default=False)
    estimated_cost_usd: Mapped[Decimal] = mapped_column(TOTAL_USD)
    actual_cost_usd: Mapped[Decimal] = mapped_column(TOTAL_USD, default=Decimal(0))
    # An estimate of what was probably paid besides, such as for calls that timed out
    # or a service that doesn't say how many tokens it used.
    unreported_cost_usd: Mapped[Decimal] = mapped_column(TOTAL_USD, default=Decimal(0))

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunVersion(UUIDPrimaryKeyMixin, ProjectMixin, Base):
    """
    One side of a run's comparison. It has its own id because a run may compare
    a prompt version with itself, to see how much results vary by chance.
    """

    __tablename__ = "run_versions"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("id", "run_id"),
        UniqueConstraint("run_id", "position"),
        project_link("run_id", "runs", ondelete="CASCADE"),
        project_link("prompt_version_id", "prompt_versions"),
    )

    run_id: Mapped[uuid.UUID]
    # 0 is the current version; the others are compared with it.
    position: Mapped[int]
    prompt_version_id: Mapped[uuid.UUID] = mapped_column(index=True)

    # Where the prompt's connection led when the run was set up. It can change, and
    # one run must not mix answers from two places.
    provider: Mapped[Provider] = mapped_column(text_enum(Provider, name="provider"))
    base_url: Mapped[str | None] = mapped_column(String(500))

    # What was expected of all this version's answers.
    estimated_input_tokens: Mapped[int] = mapped_column(BigInteger)
    estimated_output_tokens: Mapped[int] = mapped_column(BigInteger)
    output_basis: Mapped[OutputBasis] = mapped_column(
        text_enum(OutputBasis, name="output_basis")
    )
    estimated_cost_usd: Mapped[Decimal] = mapped_column(TOTAL_USD)
    # Null if the prompt doesn't limit its output.
    highest_cost_usd: Mapped[Decimal | None] = mapped_column(TOTAL_USD)


class RunScorer(ProjectMixin, Base):
    """A scorer that a run uses. Only the primary one decides the verdict."""

    __tablename__ = "run_scorers"
    __table_args__ = (
        project_link("run_id", "runs", ondelete="CASCADE"),
        project_link("scorer_version_id", "scorer_versions"),
        Index(
            "uq_run_scorers_primary",
            "run_id",
            unique=True,
            postgresql_where=text("is_primary"),
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    scorer_version_id: Mapped[uuid.UUID] = mapped_column(primary_key=True, index=True)
    is_primary: Mapped[bool] = mapped_column(default=False)


class Result(UUIDPrimaryKeyMixin, ProjectMixin, CreatedAtMixin, Base):
    """
    One version's answer to one case. The unique constraint is what makes it
    safe to run a job twice: the second answer can't be saved.
    """

    __tablename__ = "results"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("run_id", "run_version_id", "test_case_id", "repeat"),
        project_link("run_id", "runs", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["run_version_id", "run_id"],
            ["run_versions.id", "run_versions.run_id"],
            ondelete="CASCADE",
        ),
        # Together these keep a run to the cases of its own dataset version.
        ForeignKeyConstraint(
            ["dataset_version_id", "run_id"],
            ["runs.dataset_version_id", "runs.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["test_case_id", "dataset_version_id"],
            ["test_cases.id", "test_cases.dataset_version_id"],
        ),
        CheckConstraint(
            "num_nonnulls(answer, error) = 1", name="either_answer_or_error"
        ),
    )

    run_id: Mapped[uuid.UUID]
    run_version_id: Mapped[uuid.UUID] = mapped_column(index=True)
    dataset_version_id: Mapped[uuid.UUID]
    test_case_id: Mapped[uuid.UUID] = mapped_column(index=True)
    repeat: Mapped[int]
    answer: Mapped[str | None] = mapped_column(Text)
    # Null without an answer. It's how a cut-off answer can be told from a whole one.
    stop_reason: Mapped[StopReason | None] = mapped_column(
        text_enum(StopReason, name="stop_reason")
    )
    # The exact model that answered, as the provider calls it.
    model: Mapped[str | None] = mapped_column(String(200))
    error: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    # Null with an answer if the service didn't say how many tokens it used.
    cost_usd: Mapped[Decimal | None] = mapped_column(TOTAL_USD)
    latency_ms: Mapped[int | None]


class Score(UUIDPrimaryKeyMixin, ProjectMixin, CreatedAtMixin, Base):
    """What one scorer made of one result."""

    __tablename__ = "scores"
    __table_args__ = (
        UniqueConstraint("result_id", "scorer_version_id"),
        project_link("result_id", "results", ondelete="CASCADE"),
        project_link("scorer_version_id", "scorer_versions"),
        CheckConstraint("num_nonnulls(value, error) = 1", name="either_value_or_error"),
    )

    result_id: Mapped[uuid.UUID]
    scorer_version_id: Mapped[uuid.UUID] = mapped_column(index=True)
    # Pass/fail scorers use 1 and 0.
    value: Mapped[float | None]
    reason: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
