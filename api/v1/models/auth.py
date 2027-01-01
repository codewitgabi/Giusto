import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from api.v1.models.base import (
    Base,
    CreatedAtMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    text_enum,
)


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    # Always lower case, so one address can't have two accounts.
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))


class UserSession(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A browser that's signed in. Deleting the row signs it out."""

    __tablename__ = "user_sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # The token itself is only in the browser's cookie.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuthAction(StrEnum):
    SIGN_IN = "sign_in"
    SIGN_UP = "sign_up"


class AuthAttempt(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """
    A recent sign-in or sign-up, kept to limit how many one visitor can try. A
    sign-in is removed again when it succeeds.
    """

    __tablename__ = "auth_attempts"
    __table_args__ = (
        Index("ix_auth_attempts_email", "email_hash", "created_at"),
        Index("ix_auth_attempts_address", "address", "created_at"),
        Index("ix_auth_attempts_created_at", "created_at"),
    )

    action: Mapped[AuthAction] = mapped_column(text_enum(AuthAction, name="action"))
    # Hashed because people sometimes type their password in the email field.
    email_hash: Mapped[str] = mapped_column(String(64))
    address: Mapped[str] = mapped_column(String(100))
