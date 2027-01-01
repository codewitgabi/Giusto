"""Every model is imported here so Alembic can see its table."""

from api.v1.models.base import Base

__all__ = ["Base"]
