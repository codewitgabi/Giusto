from enum import StrEnum

from sqlalchemy import CheckConstraint, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    ProjectMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    text_enum,
)


class Provider(StrEnum):
    OPENAI = "openai"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"
    # Any service with an OpenAI-compatible API, at the connection's own address.
    CUSTOM = "custom"


class Connection(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    """How a project calls models: a provider, and the project's own key for it."""

    __tablename__ = "connections"
    __table_args__ = (
        UniqueConstraint("id", "project_id"),
        UniqueConstraint("project_id", "name"),
        CheckConstraint(
            "(provider = 'custom') = (base_url IS NOT NULL)", name="address"
        ),
        CheckConstraint(
            "provider = 'custom' OR encrypted_key IS NOT NULL", name="has_key"
        ),
    )

    # Prompt versions refer to it by name, so the name never changes.
    name: Mapped[str] = mapped_column(String(50))
    provider: Mapped[Provider] = mapped_column(text_enum(Provider, name="provider"))
    base_url: Mapped[str | None] = mapped_column(String(500))
    # Only ``connection_service`` can read this. A custom service may need no key.
    encrypted_key: Mapped[bytes | None] = mapped_column(LargeBinary)
