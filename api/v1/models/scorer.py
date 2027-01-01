import uuid
from typing import Any

from sqlalchemy import String, UniqueConstraint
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


class Scorer(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    __tablename__ = "scorers"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("project_id", "name"),
    )

    name: Mapped[str] = mapped_column(String(200))


class ScorerVersion(UUIDPrimaryKeyMixin, ProjectMixin, CreatedAtMixin, Base):
    """
    How a scorer worked at one point, such as a judge's rubric and model. A
    trigger refuses any change, so a score always shows what produced it.
    """

    __tablename__ = "scorer_versions"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("scorer_id", "number"),
        project_link("scorer_id", "scorers", ondelete="CASCADE"),
    )

    scorer_id: Mapped[uuid.UUID]
    number: Mapped[int]
    kind: Mapped[str] = mapped_column(String(50))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
