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


class Prompt(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    __tablename__ = "prompts"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("project_id", "name"),
    )

    name: Mapped[str] = mapped_column(String(200))


class PromptVersion(UUIDPrimaryKeyMixin, ProjectMixin, CreatedAtMixin, Base):
    """A prompt with its model and settings. A trigger refuses any change."""

    __tablename__ = "prompt_versions"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("prompt_id", "number"),
        project_link("prompt_id", "prompts", ondelete="CASCADE"),
    )

    prompt_id: Mapped[uuid.UUID]
    number: Mapped[int]
    # Chat messages in order, each with a role and content.
    messages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB(none_as_null=True))
    # The name of one of the project's connections.
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(200))
    # Model settings, such as temperature.
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
