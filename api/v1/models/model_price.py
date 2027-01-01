import uuid
from decimal import Decimal

from sqlalchemy import CheckConstraint, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    ProjectMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    project_link,
)

USD_PER_MILLION = Numeric(18, 6)


class ModelPrice(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    """A project's own price for a model, used instead of the known one."""

    __tablename__ = "model_prices"
    __table_args__ = (
        UniqueConstraint("connection_id", "model"),
        project_link("connection_id", "connections", ondelete="CASCADE"),
        CheckConstraint(
            "input_usd_per_million >= 0 AND output_usd_per_million >= 0",
            name="not_negative",
        ),
    )

    connection_id: Mapped[uuid.UUID]
    model: Mapped[str] = mapped_column(String(200))
    # Zero means that it's free, such as a model on the project's own machine.
    input_usd_per_million: Mapped[Decimal] = mapped_column(USD_PER_MILLION)
    output_usd_per_million: Mapped[Decimal] = mapped_column(USD_PER_MILLION)
