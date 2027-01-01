import uuid
from dataclasses import dataclass
from typing import Any

from pydantic.alias_generators import to_camel
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from api.database import AppSession
from api.v1.models import Connection, Prompt, PromptVersion
from api.v1.services.providers import Message, ModelSettings, prices
from api.v1.utils.exceptions import APIError

# For lists, as one version can hold 2 MB of messages.
_WITHOUT_CONTENT = (
    defer(PromptVersion.messages, raiseload=True),
    defer(PromptVersion.settings, raiseload=True),
)


@dataclass(frozen=True, slots=True)
class PromptContent:
    """What a version holds: everything that decides what the model is asked."""

    messages: list[Message]
    connection: str
    model: str
    settings: ModelSettings

    def columns(self) -> dict[str, Any]:
        return {
            "messages": [message.model_dump() for message in self.messages],
            "provider": self.connection,
            "model": self.model,
            "settings": self.settings.model_dump(mode="json", exclude_none=True),
        }


class PromptService:
    async def create(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        name: str,
        content: PromptContent,
    ) -> tuple[Prompt, PromptVersion]:
        """Save a new prompt with its first version."""
        await self._check(session, project_id, content)
        prompt = await session.scalar(
            upsert(Prompt)
            .values(project_id=project_id, name=name)
            .on_conflict_do_nothing(index_elements=[Prompt.project_id, Prompt.name])
            .returning(Prompt)
        )
        if prompt is None:
            raise self._name_taken()
        return prompt, await self._add_version(session, prompt, 1, content)

    async def save_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        base_version: int,
        content: PromptContent,
    ) -> tuple[PromptVersion, bool]:
        """
        Save a prompt's next version, and return it with whether it's new. If the
        last one is the same, it's returned instead, so saving twice is harmless.
        Otherwise refused if there's a version since the one it's based on.
        """
        # Locked, so that two saves can't both become the next version.
        prompt = await self._get(session, project_id, prompt_id, lock=True)
        last = await session.scalar(
            select(PromptVersion)
            .where(PromptVersion.prompt_id == prompt.id)
            .order_by(PromptVersion.number.desc())
            .limit(1)
        )
        columns = content.columns()
        if all(getattr(last, name) == value for name, value in columns.items()):
            return last, False
        if last.number != base_version:
            raise APIError(
                409,
                "version_outdated",
                "The prompt has another version since this one",
                last_version=last.number,
            )
        await self._check(session, project_id, content)
        return await self._add_version(session, prompt, last.number + 1, content), True

    async def list_all(
        self, session: AppSession, project_id: uuid.UUID
    ) -> list[tuple[Prompt, PromptVersion]]:
        """
        Return a project's prompts by name, each with its last version, which comes
        without its messages and settings.
        """
        last = (
            select(PromptVersion.id)
            .where(PromptVersion.project_id == project_id)
            .ext(distinct_on(PromptVersion.prompt_id))
            .order_by(PromptVersion.prompt_id, PromptVersion.number.desc())
        ).subquery()
        rows = await session.execute(
            select(Prompt, PromptVersion)
            .join(PromptVersion, PromptVersion.prompt_id == Prompt.id)
            .join(last, last.c.id == PromptVersion.id)
            .options(*_WITHOUT_CONTENT)
            .where(Prompt.project_id == project_id)
            .order_by(Prompt.name)
        )
        return [(prompt, version) for prompt, version in rows]

    async def list_versions(
        self, session: AppSession, project_id: uuid.UUID, prompt_id: uuid.UUID
    ) -> list[PromptVersion]:
        """Return the versions, newest first, without their messages and settings."""
        prompt = await self._get(session, project_id, prompt_id)
        versions = await session.scalars(
            select(PromptVersion)
            .options(*_WITHOUT_CONTENT)
            .where(PromptVersion.prompt_id == prompt.id)
            .order_by(PromptVersion.number.desc())
        )
        return list(versions)

    async def get_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        number: int,
    ) -> PromptVersion:
        version = await session.scalar(
            select(PromptVersion).where(
                PromptVersion.project_id == project_id,
                PromptVersion.prompt_id == prompt_id,
                PromptVersion.number == number,
            )
        )
        if version is None:
            raise APIError(404, "not_found")
        return version

    async def rename(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        name: str,
    ) -> Prompt:
        prompt = await self._get(session, project_id, prompt_id, lock=True)
        prompt.name = name
        try:
            await session.commit()
        except IntegrityError:
            # The name is all that changed.
            raise self._name_taken() from None
        return prompt

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, prompt_id: uuid.UUID
    ) -> None:
        """Delete a prompt with all its versions, unless a run has used one."""
        prompt = await self._get(session, project_id, prompt_id, lock=True)
        try:
            await session.execute(delete(Prompt).where(Prompt.id == prompt.id))
            await session.commit()
        except IntegrityError:
            raise APIError(
                409,
                "prompt_in_use",
                "A run has used this prompt, and its results refer to it",
            ) from None

    async def _get(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        prompt_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Prompt:
        query = (
            select(Prompt)
            .where(Prompt.id == prompt_id, Prompt.project_id == project_id)
            .execution_options(populate_existing=True)
        )
        prompt = await session.scalar(query.with_for_update() if lock else query)
        if prompt is None:
            raise APIError(404, "not_found")
        return prompt

    async def _check(
        self, session: AppSession, project_id: uuid.UUID, content: PromptContent
    ) -> None:
        """
        Refuse what couldn't run: a connection the project doesn't have, or a setting
        that the model is known not to accept. For a model that isn't known, its
        provider decides when it's called.
        """
        connection = await session.scalar(
            select(Connection).where(
                Connection.project_id == project_id,
                Connection.name == content.connection,
            )
        )
        if connection is None:
            raise APIError(
                404, "connection_not_found", "The project has no such connection"
            )
        refused = prices.find_refused(
            connection.provider, content.model, content.settings
        )
        if refused:
            name = to_camel(refused.setting)
            raise APIError(
                422,
                "unsupported_setting",
                f"The model {refused.reason}: {name}",
                setting=name,
            )

    async def _add_version(
        self, session: AppSession, prompt: Prompt, number: int, content: PromptContent
    ) -> PromptVersion:
        version = PromptVersion(
            project_id=prompt.project_id,
            prompt_id=prompt.id,
            number=number,
            **content.columns(),
        )
        session.add(version)
        await session.commit()
        return version

    @staticmethod
    def _name_taken() -> APIError:
        return APIError(409, "name_taken", "The project has a prompt with this name")


prompt_service = PromptService()

__all__ = ["prompt_service"]
