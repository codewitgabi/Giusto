import asyncio
import json
import re
import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from api.database import AppSession
from api.v1.models import Scorer, ScorerVersion
from api.v1.schemas.scorer import (
    ContainsCheck,
    ExactCheck,
    JsonSchemaCheck,
    RegexCheck,
    ScorerConfig,
)
from api.v1.services import checks
from api.v1.services.checks import Scored
from api.v1.utils.exceptions import APIError
from api.v1.utils.text import storable

MAX_SCHEMA_LENGTH = 50_000
# A response can't hold much more than this.
MAX_SCHEMA_DEPTH = 64
# Each can take a lot of memory, and a place among the threads that others need.
CHECKS_AT_ONCE = 4

# As JSON writes it. After another backslash, it's only the text "\\u0000".
_NUL = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")

# For lists, as a config can be long.
_WITHOUT_CONFIG = defer(ScorerVersion.config, raiseload=True)


def _score(config: ScorerConfig, answer: str, expected: Any) -> Scored:
    match config:
        case ExactCheck():
            return checks.check_exact(
                answer, config.text, expected, ignore_case=config.ignore_case
            )
        case ContainsCheck():
            return checks.check_contains(
                answer, config.text, expected, ignore_case=config.ignore_case
            )
        case RegexCheck():
            return checks.check_regex(
                answer, config.pattern, ignore_case=config.ignore_case
            )
        case JsonSchemaCheck():
            return checks.check_json_schema(
                answer, config.json_schema, allow_code_block=config.allow_code_block
            )


def _verify(config: ScorerConfig) -> None:
    try:
        text = json.dumps(config.model_dump(), ensure_ascii=False, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValueError("The schema isn't valid JSON") from None
    if _NUL.search(text) or storable(text) != text:
        raise ValueError("The scorer has a character that can't be saved")
    match config:
        case RegexCheck():
            checks.verify_pattern(config.pattern)
        case JsonSchemaCheck():
            schema = json.dumps(config.json_schema, ensure_ascii=False)
            if len(schema) > MAX_SCHEMA_LENGTH:
                raise ValueError(
                    f"The schema has more than {MAX_SCHEMA_LENGTH:,} characters"
                )
            if _is_deeper(config.json_schema, MAX_SCHEMA_DEPTH):
                raise ValueError(
                    f"The schema is nested more than {MAX_SCHEMA_DEPTH} levels deep"
                )
            checks.verify_schema(config.json_schema)


def _is_deeper(value: Any, most: int) -> bool:
    level = [value]
    for _ in range(most):
        level = [
            inner
            for outer in level
            if isinstance(outer, dict | list)
            for inner in (outer.values() if isinstance(outer, dict) else outer)
        ]
    return any(isinstance(value, dict | list) for value in level)


def _columns(config: ScorerConfig) -> tuple[str, dict[str, Any]]:
    return config.kind, config.model_dump(exclude={"kind"})


def _comparable(kind: str, config: dict[str, Any]) -> tuple[str, str]:
    # As text, because in Python a schema with 1 equals the same one with true.
    return kind, json.dumps(config, sort_keys=True)


class ScorerService:
    def __init__(self) -> None:
        self._places = asyncio.Semaphore(CHECKS_AT_ONCE)

    async def create(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        name: str,
        config: ScorerConfig,
    ) -> tuple[Scorer, ScorerVersion]:
        """Save a new scorer with its first version."""
        await self._verify(config)
        scorer = await session.scalar(
            upsert(Scorer)
            .values(project_id=project_id, name=name)
            .on_conflict_do_nothing(index_elements=[Scorer.project_id, Scorer.name])
            .returning(Scorer)
        )
        if scorer is None:
            raise self._name_taken()
        return scorer, await self._add_version(session, scorer, 1, config)

    async def save_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        scorer_id: uuid.UUID,
        base_version: int,
        config: ScorerConfig,
    ) -> tuple[ScorerVersion, bool]:
        """
        Save a scorer's next version, and return it with whether it's new. If the
        last one is the same, it's returned instead, so saving twice is harmless.
        Otherwise refused if there's a version since the one it's based on.
        """
        # First, as it can take a while, and others may need what's locked.
        await self._verify(config)
        # Locked, so that two saves can't both become the next version.
        scorer = await self._get(session, project_id, scorer_id, lock=True)
        last = await session.scalar(
            select(ScorerVersion)
            .where(ScorerVersion.scorer_id == scorer.id)
            .order_by(ScorerVersion.number.desc())
            .limit(1)
        )
        if _comparable(last.kind, last.config) == _comparable(*_columns(config)):
            return last, False
        if last.number != base_version:
            raise APIError(
                409,
                "version_outdated",
                "The scorer has another version since this one",
                last_version=last.number,
            )
        return await self._add_version(session, scorer, last.number + 1, config), True

    async def list_all(
        self, session: AppSession, project_id: uuid.UUID
    ) -> list[tuple[Scorer, ScorerVersion]]:
        """
        Return a project's scorers by name, each with its last version, which comes
        without its config.
        """
        last = (
            select(ScorerVersion.id)
            .where(ScorerVersion.project_id == project_id)
            .ext(distinct_on(ScorerVersion.scorer_id))
            .order_by(ScorerVersion.scorer_id, ScorerVersion.number.desc())
        ).subquery()
        rows = await session.execute(
            select(Scorer, ScorerVersion)
            .join(ScorerVersion, ScorerVersion.scorer_id == Scorer.id)
            .join(last, last.c.id == ScorerVersion.id)
            .options(_WITHOUT_CONFIG)
            .where(Scorer.project_id == project_id)
            .order_by(Scorer.name)
        )
        return [(scorer, version) for scorer, version in rows]

    async def list_versions(
        self, session: AppSession, project_id: uuid.UUID, scorer_id: uuid.UUID
    ) -> list[ScorerVersion]:
        """Return the versions, newest first, without their configs."""
        scorer = await self._get(session, project_id, scorer_id)
        versions = await session.scalars(
            select(ScorerVersion)
            .options(_WITHOUT_CONFIG)
            .where(ScorerVersion.scorer_id == scorer.id)
            .order_by(ScorerVersion.number.desc())
        )
        return list(versions)

    async def get_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        scorer_id: uuid.UUID,
        number: int,
    ) -> ScorerVersion:
        version = await session.scalar(
            select(ScorerVersion).where(
                ScorerVersion.project_id == project_id,
                ScorerVersion.scorer_id == scorer_id,
                ScorerVersion.number == number,
            )
        )
        if version is None:
            raise APIError(404, "not_found")
        return version

    async def rename(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        scorer_id: uuid.UUID,
        name: str,
    ) -> Scorer:
        scorer = await self._get(session, project_id, scorer_id, lock=True)
        scorer.name = name
        try:
            await session.commit()
        except IntegrityError:
            # The name is all that changed.
            raise self._name_taken() from None
        return scorer

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, scorer_id: uuid.UUID
    ) -> None:
        """Delete a scorer with all its versions, unless a run has used one."""
        scorer = await self._get(session, project_id, scorer_id, lock=True)
        try:
            await session.execute(delete(Scorer).where(Scorer.id == scorer.id))
            await session.commit()
        except IntegrityError:
            raise APIError(
                409,
                "scorer_in_use",
                "A run has used this scorer, and its results refer to it",
            ) from None

    async def try_out(self, config: ScorerConfig, answer: str, expected: Any) -> Scored:
        """Score an example. Raises a ``ScoringError`` if that gives no score."""
        await self._verify(config)
        async with self._places:
            return await asyncio.to_thread(_score, config, answer, expected)

    async def _get(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        scorer_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Scorer:
        query = (
            select(Scorer)
            .where(Scorer.id == scorer_id, Scorer.project_id == project_id)
            .execution_options(populate_existing=True)
        )
        scorer = await session.scalar(query.with_for_update() if lock else query)
        if scorer is None:
            raise APIError(404, "not_found")
        return scorer

    async def _verify(self, config: ScorerConfig) -> None:
        """Refuse a pattern or schema that could never give a score."""
        try:
            async with self._places:
                await asyncio.to_thread(_verify, config)
        except ValueError as error:
            raise APIError(422, "invalid_scorer", storable(str(error))) from None

    async def _add_version(
        self, session: AppSession, scorer: Scorer, number: int, config: ScorerConfig
    ) -> ScorerVersion:
        kind, values = _columns(config)
        version = ScorerVersion(
            project_id=scorer.project_id,
            scorer_id=scorer.id,
            number=number,
            kind=kind,
            config=values,
        )
        session.add(version)
        await session.commit()
        return version

    @staticmethod
    def _name_taken() -> APIError:
        return APIError(409, "name_taken", "The project has a scorer with this name")


scorer_service = ScorerService()

__all__ = ["scorer_service"]
