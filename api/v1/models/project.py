from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class Project(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Owns everything else. Deleting a project deletes all of its rows."""

    __tablename__ = "projects"

    name: Mapped[str] = mapped_column(String(200))
