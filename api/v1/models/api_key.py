from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    CreatedAtMixin,
    ProjectMixin,
    UUIDPrimaryKeyMixin,
)


class ApiKey(UUIDPrimaryKeyMixin, ProjectMixin, CreatedAtMixin, Base):
    """Lets a program use one project. Deleting the row revokes the key."""

    __tablename__ = "api_keys"

    name: Mapped[str] = mapped_column(String(100))
    # The first characters, so people can tell their keys apart.
    prefix: Mapped[str] = mapped_column(String(20))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # Accurate to about a minute.
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
