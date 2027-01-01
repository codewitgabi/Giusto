from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    ProjectMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    text_enum,
)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    FAILED = "failed"


class Job(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    """
    Background work that isn't finished. A job is deleted when it succeeds, so
    the table holds only waiting, running, and failed jobs.
    """

    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_queued", "run_at", postgresql_where=text("status = 'queued'")),
        Index(
            "ix_jobs_running",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
    )

    kind: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    status: Mapped[JobStatus] = mapped_column(
        text_enum(JobStatus, name="status"), default=JobStatus.QUEUED
    )
    # Counts the attempt that's running now.
    attempts: Mapped[int] = mapped_column(default=0)

    # Times use the database's clock, since workers' clocks can differ.
    run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # When the job was last sent to Redis. Null means it still has to be.
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    worker_id: Mapped[str | None] = mapped_column(String(300))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
