import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_UP, Decimal
from typing import Any

from sqlalchemy import Select, delete, func, select, tuple_

from api.database import AppSession
from api.v1.models import (
    Connection,
    Dataset,
    DatasetVersion,
    Prompt,
    PromptVersion,
    Result,
    Run,
    RunStatus,
    RunVersion,
    TestCase,
)
from api.v1.services.model_price import model_price_service
from api.v1.services.providers import ModelSettings, prices
from api.v1.services.run_estimate import (
    Estimate,
    PromptMeasure,
    RunProblem,
    RunProblemType,
)
from api.v1.utils.exceptions import APIError

CASES_AT_ONCE = 1000
# How many of a prompt's past answers say how long the next ones will be.
PAST_ANSWERS = 1000

# By default a run may cost this many times what's expected, as the length of the
# answers is a guess, but always at least a cent.
DEFAULT_CAP_FACTOR = 2
SMALLEST_DEFAULT_CAP = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class RunSetup:
    dataset_version_id: uuid.UUID
    current_version_id: uuid.UUID
    new_version_id: uuid.UUID
    repeats: int
    parallel_calls: int
    max_average_cost_usd: Decimal | None
    max_p95_latency_ms: int | None
    # None for the default.
    spending_cap_usd: Decimal | None


@dataclass(frozen=True, slots=True)
class RunCursor:
    """A place in the list of runs, which stays when the run there is deleted."""

    created_at: datetime
    run_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class RunSide:
    """One of the versions that a run compares."""

    run_version: RunVersion
    prompt: Prompt
    number: int
    connection: str
    model: str


@dataclass(frozen=True, slots=True)
class RunDetails:
    run: Run
    dataset: Dataset
    dataset_number: int
    case_count: int
    sides: list[RunSide]


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a prompt version would do in a run."""

    connection: Connection | None
    estimate: Estimate | None
    problems: list[RunProblem]


class RunService:
    async def create(
        self, session: AppSession, project_id: uuid.UUID, setup: RunSetup
    ) -> RunDetails:
        """
        Save a run that hasn't started, with its expected cost. Raises a 422 that
        lists everything that would keep it from running.
        """
        if not await session.scalar(
            select(DatasetVersion.id).where(
                DatasetVersion.id == setup.dataset_version_id,
                DatasetVersion.project_id == project_id,
            )
        ):
            raise APIError(
                404,
                "dataset_version_not_found",
                "The project has no such dataset version",
            )
        sides = {
            "currentVersionId": setup.current_version_id,
            "newVersionId": setup.new_version_id,
        }
        versions = {
            version.id: version
            for version in await session.scalars(
                select(PromptVersion).where(
                    PromptVersion.id.in_(sides.values()),
                    PromptVersion.project_id == project_id,
                )
            )
        }
        for name, version_id in sides.items():
            if version_id not in versions:
                raise APIError(
                    404,
                    "prompt_version_not_found",
                    "The project has no such prompt version",
                    field=name,
                )

        plans = await self._plan(
            session, project_id, setup.dataset_version_id, versions, setup.repeats
        )
        problems = [
            {"field": name, **problem}
            for name, version_id in sides.items()
            for problem in map(_as_fields, plans[version_id].problems)
        ]
        if problems:
            raise APIError(
                422, "invalid_run", "The run can't start as it is", errors=problems
            )

        chosen = [plans[version_id] for version_id in sides.values()]
        expected = sum((plan.estimate.cost_usd for plan in chosen), Decimal(0))
        run = Run(
            project_id=project_id,
            dataset_version_id=setup.dataset_version_id,
            repeats=setup.repeats,
            parallel_calls=setup.parallel_calls,
            max_average_cost_usd=setup.max_average_cost_usd,
            max_p95_latency_ms=setup.max_p95_latency_ms,
            spending_cap_usd=(
                _default_cap(expected)
                if setup.spending_cap_usd is None
                else setup.spending_cap_usd
            ),
            estimated_cost_usd=expected,
        )
        session.add(run)
        await session.flush()
        for position, (version_id, plan) in enumerate(
            zip(sides.values(), chosen, strict=True)
        ):
            session.add(
                RunVersion(
                    project_id=project_id,
                    run_id=run.id,
                    position=position,
                    prompt_version_id=version_id,
                    provider=plan.connection.provider,
                    base_url=plan.connection.base_url,
                    estimated_input_tokens=plan.estimate.input_tokens,
                    estimated_output_tokens=plan.estimate.output_tokens,
                    output_basis=plan.estimate.output_basis,
                    estimated_cost_usd=plan.estimate.cost_usd,
                    highest_cost_usd=plan.estimate.highest_cost_usd,
                )
            )
        await session.commit()
        return await self.get(session, project_id, run.id)

    async def get(
        self, session: AppSession, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> RunDetails:
        """Return a run. Raises a 404 if the project has no such one."""
        found = await self._details(session, _runs(project_id).where(Run.id == run_id))
        if not found:
            raise APIError(404, "not_found")
        return found[0]

    async def list_page(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        *,
        before: RunCursor | None,
        limit: int,
    ) -> tuple[list[RunDetails], RunCursor | None]:
        """
        Return the newest runs, or the ones just older than ``before``, and where to
        continue if there are more.
        """
        query = _runs(project_id)
        if before is not None:
            query = query.where(
                tuple_(Run.created_at, Run.id) < (before.created_at, before.run_id)
            )
        found = await self._details(
            session,
            query.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1),
        )
        page = found[:limit]
        if len(found) <= limit:
            return page, None
        last = page[-1].run
        return page, RunCursor(last.created_at, last.id)

    async def remove(
        self, session: AppSession, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> None:
        """Delete a run with its results. Refused while it's running."""
        # Locked, so it can't start in the meantime.
        status = await session.scalar(
            select(Run.status)
            .where(Run.id == run_id, Run.project_id == project_id)
            .with_for_update()
        )
        if status is None:
            raise APIError(404, "not_found")
        if status is RunStatus.RUNNING:
            raise APIError(409, "run_is_running", "Wait for the run to stop first")
        await session.execute(delete(Run).where(Run.id == run_id))
        await session.commit()

    async def _details(
        self, session: AppSession, query: Select[tuple[Run, Dataset, int, int]]
    ) -> list[RunDetails]:
        # Read again, as a new run's amounts don't have all their decimal places yet.
        fresh = {"populate_existing": True}
        rows = (await session.execute(query, execution_options=fresh)).all()
        sides: dict[uuid.UUID, list[RunSide]] = {row[0].id: [] for row in rows}
        for run_version, prompt, *version in await session.execute(
            # Without its messages, which can be long.
            select(
                RunVersion,
                Prompt,
                PromptVersion.number,
                PromptVersion.provider,
                PromptVersion.model,
            )
            .join(PromptVersion, PromptVersion.id == RunVersion.prompt_version_id)
            .join(Prompt, Prompt.id == PromptVersion.prompt_id)
            .where(RunVersion.run_id.in_(sides))
            .order_by(RunVersion.position)
            .execution_options(**fresh)
        ):
            sides[run_version.run_id].append(RunSide(run_version, prompt, *version))
        return [
            RunDetails(run, dataset, number, case_count, sides[run.id])
            for run, dataset, number, case_count in rows
        ]

    async def _plan(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        dataset_version_id: uuid.UUID,
        versions: Mapping[uuid.UUID, PromptVersion],
        repeats: int,
    ) -> dict[uuid.UUID, _Plan]:
        """Work out what each version would do with a dataset version's cases."""
        measures = {
            version_id: await asyncio.to_thread(PromptMeasure, version.messages)
            for version_id, version in versions.items()
        }
        next_position = 0
        while cases := (
            await session.execute(
                select(TestCase.position, TestCase.input)
                .where(
                    TestCase.dataset_version_id == dataset_version_id,
                    TestCase.position >= next_position,
                )
                .order_by(TestCase.position)
                .limit(CASES_AT_ONCE)
            )
        ).all():
            await asyncio.to_thread(_measure, measures.values(), cases)
            next_position = cases[-1].position + 1

        return {
            version_id: await self._plan_version(
                session, project_id, version, measures[version_id], repeats
            )
            for version_id, version in versions.items()
        }

    async def _plan_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        version: PromptVersion,
        measure: PromptMeasure,
        repeats: int,
    ) -> _Plan:
        problems = measure.problems()
        connection = await session.scalar(
            select(Connection).where(
                Connection.project_id == project_id,
                Connection.name == version.provider,
            )
        )
        if connection is None:
            problems.append(
                RunProblem(
                    RunProblemType.CONNECTION_NOT_FOUND,
                    f"The project has no connection named {version.provider} any more",
                )
            )
            return _Plan(None, None, problems)

        settings = ModelSettings(**version.settings)
        # It was checked when the prompt was saved, but the connection can have
        # another provider since, and the list of what models accept changes.
        refused = prices.find_refused(connection.provider, version.model, settings)
        if refused:
            problems.append(
                RunProblem(
                    RunProblemType.UNSUPPORTED_SETTING,
                    f"The model {refused.reason}: {refused.setting}",
                )
            )
        price = await model_price_service.find(
            session, project_id, version.provider, version.model
        )
        if price is None:
            problems.append(
                RunProblem(
                    RunProblemType.PRICE_MISSING,
                    "Enter the model's price first, or 0 if it's free",
                )
            )
        if problems:
            return _Plan(connection, None, problems)
        estimate = await asyncio.to_thread(
            measure.estimate,
            price,
            repeats=repeats,
            past_output_tokens=await self._past_output_tokens(
                session, version.id, connection
            ),
            max_output_tokens=settings.max_output_tokens,
        )
        return _Plan(connection, estimate, [])

    async def _past_output_tokens(
        self,
        session: AppSession,
        prompt_version_id: uuid.UUID,
        connection: Connection,
    ) -> int | None:
        """
        Return the average length of a prompt version's latest answers from where
        its connection leads now, as another service's can be far longer.
        """
        latest = (
            select(Result.output_tokens)
            .join(RunVersion, RunVersion.id == Result.run_version_id)
            .where(
                RunVersion.prompt_version_id == prompt_version_id,
                RunVersion.provider == connection.provider,
                RunVersion.base_url.is_not_distinct_from(connection.base_url),
                Result.output_tokens.is_not(None),
            )
            .order_by(Result.created_at.desc())
            .limit(PAST_ANSWERS)
            .subquery()
        )
        average = await session.scalar(select(func.avg(latest.c.output_tokens)))
        return None if average is None else round(average)


def _runs(project_id: uuid.UUID) -> Select[tuple[Run, Dataset, int, int]]:
    case_count = (
        select(func.count())
        .where(TestCase.dataset_version_id == Run.dataset_version_id)
        .scalar_subquery()
    )
    return (
        select(Run, Dataset, DatasetVersion.number, case_count)
        .join(DatasetVersion, DatasetVersion.id == Run.dataset_version_id)
        .join(Dataset, Dataset.id == DatasetVersion.dataset_id)
        .where(Run.project_id == project_id)
    )


def _measure(
    measures: Sequence[PromptMeasure], cases: Sequence[tuple[int, dict[str, Any]]]
) -> None:
    for position, values in cases:
        for measure in measures:
            measure.add(position, values)


def _default_cap(expected: Decimal) -> Decimal:
    cap = (expected * DEFAULT_CAP_FACTOR).quantize(SMALLEST_DEFAULT_CAP, ROUND_UP)
    return max(cap, SMALLEST_DEFAULT_CAP)


def _as_fields(problem: RunProblem) -> dict[str, Any]:
    fields = {
        "message": problem.message,
        "type": problem.type.value,
        "variable": problem.variable,
        "case_count": problem.case_count,
        "first_positions": problem.first_positions,
    }
    return {name: value for name, value in fields.items() if value is not None}


run_service = RunService()

__all__ = ["run_service"]
