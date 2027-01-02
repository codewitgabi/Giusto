"""
Finds the answers that a project already has to the same calls, so that they aren't
bought again.

Each answer is used at most once in a run. Repeats therefore stay independent, and a
prompt that's compared with itself still gets different answers.
"""

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Integer,
    Uuid,
    column,
    func,
    literal,
    select,
    values,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from api.database import AppSession
from api.v1.models import PromptVersion, Provider, Result, Run
from api.v1.models.base import utc_now
from api.v1.services.prompt_template import as_text, find_variables
from api.v1.services.providers import ModelSettings

# Providers change models without renaming them, so an older answer could mislead.
REUSE_FOR = timedelta(days=7)

# Raise it when the same call would be sent to a provider differently.
_KEY_VERSION = 1


@dataclass(frozen=True, slots=True)
class MissingAnswer:
    """An answer that a run still needs, and the key of the call that gets it."""

    key: bytes
    run_version_id: uuid.UUID
    test_case_id: uuid.UUID
    repeat: int


def oldest_reusable() -> datetime:
    """Return since when an answer must have been given for a run that starts now."""
    return utc_now() - REUSE_FOR


class CallKeys:
    """
    Gives the calls of one prompt their keys. Calls with the same key ask the same of
    the same model.
    """

    def __init__(
        self, provider: Provider, base_url: str | None, prompt: PromptVersion
    ) -> None:
        texts = [message["content"] for message in prompt.messages]
        self._variables = sorted(find_variables(texts))
        settings = ModelSettings(**prompt.settings)
        parts = [
            _KEY_VERSION,
            provider.value,
            base_url,
            prompt.model,
            settings.model_dump(mode="json", exclude_none=True),
            [[message["role"], message["content"]] for message in prompt.messages],
        ]
        self._start = hashlib.sha256(json.dumps(parts, sort_keys=True).encode())

    def find(self, inputs: Mapping[str, Any]) -> bytes | None:
        """
        Return the key for a test case, or None if it lacks a variable. It hashes the
        values without filling them in, as a prompt can use a long one many times.
        """
        key = self._start.copy()
        for name in self._variables:
            if name not in inputs:
                return None
            value = as_text(inputs[name]).encode(errors="surrogatepass")
            # With its length, so that two values can't be taken for two others.
            key.update(b"%d:" % len(value))
            key.update(value)
        return key.digest()


class SavedAnswerService:
    async def count(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        keys: Collection[bytes],
        *,
        since: datetime,
        run_id: uuid.UUID | None,
    ) -> dict[bytes, int]:
        """Count the answers that a run can use, which may not exist yet."""
        rows = await session.execute(
            select(Result.call_key, func.count())
            .where(*_usable(project_id, keys, since, run_id))
            .group_by(Result.call_key)
        )
        return {key: count for key, count in rows}

    async def reuse(
        self, session: AppSession, run: Run, missing: Sequence[MissingAnswer]
    ) -> None:
        """
        Copy saved answers into a run, as far as there are any. They keep their cost
        and response time, but nothing is added to what the run has spent.
        """
        wanted: dict[bytes, list[MissingAnswer]] = defaultdict(list)
        for answer in missing:
            wanted[answer.key].append(answer)
        ranked = (
            select(
                Result.id,
                Result.call_key,
                func.row_number()
                .over(
                    partition_by=Result.call_key,
                    order_by=(Result.created_at, Result.id),
                )
                .label("rank"),
            )
            .where(*_usable(run.project_id, wanted.keys(), run.reuse_since, run.id))
            .subquery()
        )
        found = await session.execute(
            select(ranked.c.id, ranked.c.call_key, ranked.c.rank).where(
                ranked.c.rank <= max(map(len, wanted.values()), default=0)
            )
        )
        pairs = []
        for source_id, key, rank in found:
            if rank <= len(wanted[key]):
                target = wanted[key][rank - 1]
                pairs.append(
                    (
                        source_id,
                        target.run_version_id,
                        target.test_case_id,
                        target.repeat,
                    )
                )
        if not pairs:
            return
        targets = values(
            column("source_id", Uuid),
            column("run_version_id", Uuid),
            column("test_case_id", Uuid),
            column("repeat", Integer),
            name="targets",
        ).data(pairs)
        kept = (
            "project_id",
            "call_key",
            "answer",
            "stop_reason",
            "model",
            "input_tokens",
            "output_tokens",
            "cost_usd",
            "latency_ms",
        )
        # Copied within the database, as the answers can be long.
        await session.execute(
            insert(Result).from_select(
                [
                    "id",
                    "run_id",
                    "dataset_version_id",
                    "created_at",
                    "run_version_id",
                    "test_case_id",
                    "repeat",
                    "reused_from_id",
                    *kept,
                ],
                select(
                    func.gen_random_uuid(),
                    literal(run.id, Uuid),
                    literal(run.dataset_version_id, Uuid),
                    literal(utc_now(), DateTime(timezone=True)),
                    targets.c.run_version_id,
                    targets.c.test_case_id,
                    targets.c.repeat,
                    Result.id,
                    *(getattr(Result, name) for name in kept),
                ).join(targets, targets.c.source_id == Result.id),
                include_defaults=False,
            )
            # Another worker may have done it first.
            .on_conflict_do_nothing()
        )
        await session.commit()


def _usable(
    project_id: uuid.UUID,
    keys: Collection[bytes],
    since: datetime,
    run_id: uuid.UUID | None,
) -> list[ColumnElement[bool]]:
    conditions = [
        Result.project_id == project_id,
        Result.call_key.in_(keys),
        Result.error.is_(None),
        # A copy would be the same answer again.
        Result.reused_from_id.is_(None),
        Result.created_at >= since,
    ]
    if run_id is not None:
        used = aliased(Result)
        conditions += [
            Result.run_id != run_id,
            ~select(used.id)
            .where(used.run_id == run_id, used.reused_from_id == Result.id)
            .exists(),
        ]
    return conditions


saved_answer_service = SavedAnswerService()

__all__ = ["CallKeys", "MissingAnswer", "oldest_reusable", "saved_answer_service"]
