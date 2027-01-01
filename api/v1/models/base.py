from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import DateTime, Enum, ForeignKey, ForeignKeyConstraint, MetaData
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names so Alembic autogenerate produces stable,
# reviewable migrations (and so error handlers can read constraint names).
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base every table model inherits from."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKeyMixin:
    """Adds a UUID ``id`` primary key generated application-side."""

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class ProjectMixin:
    """
    Adds the project a row belongs to. Every table that holds a project's data
    has it, so any query can be limited to one project.
    """

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )


def project_link(
    column: str, table: str, *, ondelete: str | None = None
) -> ForeignKeyConstraint:
    """
    Return a foreign key to another table that also compares the projects, so
    the database refuses a link from one project's row to another's. The linked
    table needs a unique constraint on ``(id, project_id)``.
    """
    return ForeignKeyConstraint(
        [column, "project_id"],
        [f"{table}.id", f"{table}.project_id"],
        ondelete=ondelete,
    )


def text_enum(enum: type[StrEnum], *, name: str) -> Enum:
    """Return a column type that saves an enum's values as checked text."""
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=20,
        values_callable=lambda members: [member.value for member in members],
    )


class CreatedAtMixin:
    """Adds a UTC-aware ``created_at`` column, for rows that never change."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class TimestampMixin(CreatedAtMixin):
    """Adds UTC-aware ``created_at`` / ``updated_at`` columns."""

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )
