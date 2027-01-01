import uuid
from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy import delete, or_, select, update

from api.database import AppSession
from api.v1.models import ApiKey, Project
from api.v1.models.base import utc_now
from api.v1.utils.security import hash_token, new_token

# Lets people and secret scanners recognise a key that has leaked.
KEY_START = "giusto_"
SHOWN_CHARACTERS = len(KEY_START) + 4

# Saving every use would add a write to every request.
LAST_USED_PRECISION = timedelta(minutes=1)


class ApiKeyService:
    async def create(
        self, session: AppSession, project_id: uuid.UUID, name: str
    ) -> tuple[ApiKey, str]:
        """Return the saved row, and the key itself, which isn't saved."""
        key = KEY_START + new_token()
        api_key = ApiKey(
            project_id=project_id,
            name=name,
            prefix=key[:SHOWN_CHARACTERS],
            key_hash=hash_token(key),
        )
        session.add(api_key)
        await session.commit()
        return api_key, key

    async def list_all(
        self, session: AppSession, project_id: uuid.UUID
    ) -> Sequence[ApiKey]:
        """Return a project's keys, newest first."""
        keys = await session.scalars(
            select(ApiKey)
            .where(ApiKey.project_id == project_id)
            .order_by(ApiKey.created_at.desc(), ApiKey.id)
        )
        return keys.all()

    async def revoke(
        self, session: AppSession, project_id: uuid.UUID, api_key_id: uuid.UUID
    ) -> bool:
        """Stop a key from working. Returns False if the project doesn't have it."""
        result = await session.execute(
            delete(ApiKey).where(
                ApiKey.id == api_key_id, ApiKey.project_id == project_id
            )
        )
        await session.commit()
        return result.rowcount > 0

    async def find_project(self, session: AppSession, key: str) -> Project | None:
        """Return the project a key belongs to, and note that it was used."""
        row = (
            await session.execute(
                select(ApiKey.id, ApiKey.last_used_at, Project)
                .join(Project, Project.id == ApiKey.project_id)
                .where(ApiKey.key_hash == hash_token(key))
            )
        ).one_or_none()
        if row is None:
            return None
        now = utc_now()
        outdated = now - LAST_USED_PRECISION
        if row.last_used_at is None or row.last_used_at < outdated:
            # Checked again, so requests sent together save it only once.
            await session.execute(
                update(ApiKey)
                .where(
                    ApiKey.id == row.id,
                    or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < outdated),
                )
                .values(last_used_at=now)
            )
            await session.commit()
        return row.Project


api_key_service = ApiKeyService()

__all__ = ["api_key_service"]
