import uuid
from typing import Any

from sqlalchemy import BigInteger, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    CreatedAtMixin,
    ProjectMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    project_link,
)


class Dataset(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    __tablename__ = "datasets"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("project_id", "name"),
    )

    name: Mapped[str] = mapped_column(String(200))


class DatasetVersion(UUIDPrimaryKeyMixin, ProjectMixin, CreatedAtMixin, Base):
    """
    A fixed set of test cases. Triggers refuse any change to a version, or to
    its cases after the transaction that created it.
    """

    __tablename__ = "dataset_versions"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("dataset_id", "number"),
        project_link("dataset_id", "datasets", ondelete="CASCADE"),
    )

    dataset_id: Mapped[uuid.UUID]
    number: Mapped[int]
    # The creating transaction, which is the only one that may add cases.
    created_in: Mapped[int] = mapped_column(
        BigInteger, server_default=text("(pg_current_xact_id()::text)::bigint")
    )


class TestCase(UUIDPrimaryKeyMixin, ProjectMixin, Base):
    __tablename__ = "test_cases"
    __table_args__ = (
        UniqueConstraint("id", "dataset_version_id"),
        UniqueConstraint("dataset_version_id", "position"),
        project_link("dataset_version_id", "dataset_versions", ondelete="CASCADE"),
    )
    # Stops pytest from collecting this as a test class.
    __test__ = False

    dataset_version_id: Mapped[uuid.UUID]
    position: Mapped[int]
    # The values that fill in the prompt's variables.
    input: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    # Null when the case has no known right answer.
    expected: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True))
