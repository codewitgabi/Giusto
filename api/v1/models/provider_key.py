from enum import StrEnum

from sqlalchemy import LargeBinary, UniqueConstraint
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


class ProviderKey(UUIDPrimaryKeyMixin, ProjectMixin, TimestampMixin, Base):
    """A project's own key for calling a model provider."""

    __tablename__ = "provider_keys"
    __table_args__ = (UniqueConstraint("project_id", "provider"),)

    provider: Mapped[Provider] = mapped_column(text_enum(Provider, name="provider"))
    # Only ``provider_key_service`` can read this.
    encrypted_key: Mapped[bytes] = mapped_column(LargeBinary)
