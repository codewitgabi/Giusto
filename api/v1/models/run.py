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
    )

    dataset_version_id: Mapped[uuid.UUID]
    status: Mapped[RunStatus] = mapped_column(
        text_enum(RunStatus, name="status"), default=RunStatus.PENDING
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

    # The run stops when its actual cost reaches the cap.
    spending_cap_usd: Mapped[Decimal] = mapped_column(TOTAL_USD)
    estimated_cost_usd: Mapped[Decimal] = mapped_column(TOTAL_USD)
    actual_cost_usd: Mapped[Decimal] = mapped_column(TOTAL_USD, default=Decimal(0))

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
    error: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    cost_usd: Mapped[Decimal | None] = mapped_column(USD)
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
