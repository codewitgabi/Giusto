import uuid

from sqlalchemy import Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    ProjectMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    project_link,
)


class HumanRating(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    """
    A reviewer's own score for a result, compared with a scorer's to see how
    far that scorer can be trusted.
    """

    __tablename__ = "human_ratings"
    __table_args__ = (
        UniqueConstraint("result_id", "scorer_id"),
        project_link("result_id", "results", ondelete="CASCADE"),
        project_link("scorer_id", "scorers", ondelete="CASCADE"),
    )

    result_id: Mapped[uuid.UUID]
    scorer_id: Mapped[uuid.UUID] = mapped_column(index=True)
    # On the scorer's scale: pass/fail ratings use 1 and 0.
    value: Mapped[float]
    note: Mapped[str | None] = mapped_column(Text)
