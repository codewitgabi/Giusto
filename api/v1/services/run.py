import asyncio
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_UP, Decimal
from itertools import product
from typing import Any

from sqlalchemy import (
    Row,
    Select,
    and_,
    delete,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.orm import aliased

from api.database import AppSession
from api.v1.models import (
    Connection,
    Dataset,
    DatasetVersion,
    Job,
    JobStatus,
    Prompt,
    PromptVersion,
    Result,
    Run,
    RunStatus,
    RunVersion,
    TestCase,
)
from api.v1.models.base import utc_now
from api.v1.services.jobs import job_service
from api.v1.services.model_price import model_price_service
from api.v1.services.providers import ModelSettings, prices
from api.v1.services.run_progress import FINISHED, run_progress_service
from api.v1.services.run_estimate import (
    Estimate,
    PromptMeasure,
    RunProblem,
    RunProblemType,
)
from api.v1.services.saved_answers import (
    CallKeys,
    oldest_reusable,
    saved_answer_service,
)
from api.v1.utils.exceptions import APIError

# What requests call the versions, in the order of their positions.
SIDES = ("currentVersionId", "newVersionId")

CASES_AT_ONCE = 1000
# How many of a prompt's past answers say how long the next ones will be.
PAST_ANSWERS = 1000

# The job that carries a run out, which only workers can do.
RUN_JOB_KIND = "runs.answer"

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
    reuse_answers: bool = True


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
    # Whether it leads somewhere else than in the run that this one repeats.
    connection_changed: bool


@dataclass(frozen=True, slots=True)
class CaseAnswers:
    """A case, with the answers of the current and the new version so far."""

    case: TestCase
    sides: tuple[list[Result], list[Result]]


@dataclass(frozen=True, slots=True)
class RunDetails:
    run: Run
    dataset: Dataset
    dataset_number: int
    case_count: int
    sides: list[RunSide]


@dataclass(frozen=True, slots=True)
class RemainingCost:
    """What it takes to give an ended run the answers it misses."""

    answers: int
    # How many of them the project has already, from other runs.
    reused_answers: int
    expected_usd: Decimal
    # What the cap becomes if no one chooses another.
    spending_cap_usd: Decimal
    # The lowest cap that leaves room for the expected cost.
    lowest_cap_usd: Decimal


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a prompt version will do in a run."""

    connection: Connection
    # For the answers that have to be bought.
    estimate: Estimate
    reused_answers: int

    def columns(self) -> dict[str, Any]:
        return {
            "provider": self.connection.provider,
            "base_url": self.connection.base_url,
            "estimated_reused_answers": self.reused_answers,
            "estimated_input_tokens": self.estimate.input_tokens,
            "estimated_output_tokens": self.estimate.output_tokens,
            **self.answer_columns(),
            "output_basis": self.estimate.output_basis,
            "estimated_cost_usd": self.estimate.cost_usd,
            "highest_cost_usd": self.estimate.highest_cost_usd,
        }

    def answer_columns(self) -> dict[str, int]:
        return {
            "input_tokens_per_answer": self.estimate.input_tokens_per_answer,
            "output_tokens_per_answer": self.estimate.output_tokens_per_answer,
        }


class RunService:
    async def create(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        setup: RunSetup,
        *,
        repeated_from_id: uuid.UUID | None = None,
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
        sides = dict(
            zip(SIDES, (setup.current_version_id, setup.new_version_id), strict=True)
        )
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

        chosen = await self._plan(
            session,
            project_id,
            setup.dataset_version_id,
            [versions[version_id] for version_id in sides.values()],
            setup.repeats,
            reuse_since=oldest_reusable() if setup.reuse_answers else None,
        )
        expected = _total(chosen)
        run = Run(
            project_id=project_id,
            repeated_from_id=repeated_from_id,
            dataset_version_id=setup.dataset_version_id,
            repeats=setup.repeats,
            parallel_calls=setup.parallel_calls,
            reuse_answers=setup.reuse_answers,
            max_average_cost_usd=setup.max_average_cost_usd,
            max_p95_latency_ms=setup.max_p95_latency_ms,
            spending_cap_usd=(
                _default_cap(expected)
                if setup.spending_cap_usd is None
                else setup.spending_cap_usd
            ),
            has_default_cap=setup.spending_cap_usd is None,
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
                    **plan.columns(),
                )
            )
        await session.commit()
        return await self.get(session, project_id, run.id)

    async def repeat(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        reuse_answers: bool,
    ) -> RunDetails:
        """Save a new run with the same setup as another. It isn't started yet."""
        run = await self._find(session, project_id, run_id)
        current, new = [
            version.id for _, version in await self._versions(session, run_id)
        ]
        setup = RunSetup(
            dataset_version_id=run.dataset_version_id,
            current_version_id=current,
            new_version_id=new,
            repeats=run.repeats,
            parallel_calls=run.parallel_calls,
            max_average_cost_usd=run.max_average_cost_usd,
            max_p95_latency_ms=run.max_p95_latency_ms,
            spending_cap_usd=None if run.has_default_cap else run.spending_cap_usd,
            reuse_answers=reuse_answers,
        )
        return await self.create(session, project_id, setup, repeated_from_id=run_id)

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

    async def start(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        confirmed_cost_usd: Decimal,
    ) -> RunDetails:
        """
        Start a pending run, for which someone confirmed the expected cost. Refused
        if it's now expected to cost more, would ask another place than when it was last
        shown, or wouldn't work any more.
        """
        run = await self._pending(session, project_id, run_id)
        reuse_since = oldest_reusable() if run.reuse_answers else None
        rows = await self._versions(session, run_id)
        plans = await self._plan(
            session,
            project_id,
            run.dataset_version_id,
            [version for _, version in rows],
            run.repeats,
            reuse_since=reuse_since,
        )
        # Planning takes a while, so only now keep others from starting it too.
        run = await self._pending(session, project_id, run_id, lock=True)
        has_moved = any(
            (run_version.provider, run_version.base_url)
            != (plan.connection.provider, plan.connection.base_url)
            for (run_version, _), plan in zip(rows, plans, strict=True)
        )
        for (run_version, _), plan in zip(rows, plans, strict=True):
            for name, value in plan.columns().items():
                setattr(run_version, name, value)
        run.estimated_cost_usd = expected = _total(plans)
        if expected > confirmed_cost_usd:
            if run.has_default_cap:
                # Or the run would stop halfway, at a cap that no one chose.
                run.spending_cap_usd = max(run.spending_cap_usd, _default_cap(expected))
        if has_moved or expected > confirmed_cost_usd:
            # Saved, so that the next look at the run shows what has changed.
            await session.commit()
            code, message = (
                ("connection_changed", "A connection leads somewhere else now")
                if has_moved
                else ("estimate_changed", "The run is now expected to cost more")
            )
            raise APIError(
                409,
                code,
                message,
                estimated_cost_usd=format(expected, "f"),
                spending_cap_usd=format(run.spending_cap_usd, "f"),
            )
        run.status = RunStatus.RUNNING
        run.started_at = utc_now()
        run.reuse_since = reuse_since
        self._enqueue(session, run)
        await session.commit()
        return await self.get(session, project_id, run_id)

    async def cancel(
        self, session: AppSession, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> RunDetails:
        """
        Start no more of a run's calls. If a worker is carrying it out, the run ends
        once the calls underway are saved, as they're paid for.
        """
        run = await self._find(session, project_id, run_id, lock=True)
        if run.status is RunStatus.RUNNING:
            # Waits for a worker that is just now taking the job, and then leaves it.
            await session.execute(
                delete(Job).where(Job.id == run.job_id, Job.status != JobStatus.RUNNING)
            )
            if await session.scalar(select(Job.id).where(Job.id == run.job_id)):
                run.is_cancelling = True
            else:
                run.status = RunStatus.CANCELLED
                run.is_cancelling = False
                run.finished_at = utc_now()
            await session.commit()
            await run_progress_service.announce(run_id)
        elif run.status is not RunStatus.CANCELLED:
            raise APIError(
                409, "run_not_running", "Only a running run can be cancelled"
            )
        return await self.get(session, project_id, run_id)

    async def remaining_cost(
        self, session: AppSession, project_id: uuid.UUID, run_id: uuid.UUID
    ) -> RemainingCost:
        """Return what resuming an ended run is expected to cost."""
        run, _, plans = await self._plan_rest(
            session, project_id, run_id, oldest_reusable()
        )
        return _remaining_cost(run, plans)

    async def resume(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        confirmed_cost_usd: Decimal,
        spending_cap_usd: Decimal | None,
    ) -> RunDetails:
        """
        Get the answers that an ended run misses, and the failed ones again. Refused
        if that's expected to cost more than what was confirmed, or than the cap.
        """
        reuse_since = oldest_reusable()
        _, rows, plans = await self._plan_rest(session, project_id, run_id, reuse_since)
        # Planning takes a while, so only now keep others from resuming it too.
        run = await self._ended(session, project_id, run_id, lock=True)
        rest = _remaining_cost(run, plans)
        cap = rest.spending_cap_usd if spending_cap_usd is None else spending_cap_usd
        if rest.expected_usd > confirmed_cost_usd:
            raise APIError(
                409,
                "estimate_changed",
                "The rest of the run is now expected to cost more",
                estimated_cost_usd=format(rest.expected_usd, "f"),
                spending_cap_usd=format(cap, "f"),
            )
        # Without answers to buy, the cap doesn't matter.
        if rest.answers > rest.reused_answers and cap < rest.lowest_cap_usd:
            raise APIError(
                409,
                "spending_cap_too_low",
                "The run would reach its spending cap before the end",
                lowest_cap_usd=format(rest.lowest_cap_usd, "f"),
            )
        all_answers = run.repeats * await session.scalar(
            select(func.count()).where(
                TestCase.dataset_version_id == run.dataset_version_id
            )
        )
        for (run_version, _), plan in zip(rows, plans, strict=True):
            if plan is None:
                continue
            for name, value in plan.answer_columns().items():
                setattr(run_version, name, value)
            # The estimate is for the whole run, so it stays once there are answers.
            if plan.estimate.answers + plan.reused_answers == all_answers:
                for name, value in plan.columns().items():
                    setattr(run_version, name, value)
        run.estimated_cost_usd = sum(
            (run_version.estimated_cost_usd for run_version, _ in rows), Decimal(0)
        )
        run.has_default_cap = run.has_default_cap and spending_cap_usd is None
        run.spending_cap_usd = cap
        run.status = RunStatus.RUNNING
        run.stop_reason = None
        run.finished_at = None
        run.reuse_since = reuse_since if run.reuse_answers else None
        await session.execute(
            delete(Result).where(Result.run_id == run_id, Result.error.is_not(None))
        )
        # It can be left if it failed, or if its worker died after ending the run.
        await session.execute(delete(Job).where(Job.id == run.job_id))
        self._enqueue(session, run)
        await session.commit()
        return await self.get(session, project_id, run_id)

    @staticmethod
    def _enqueue(session: AppSession, run: Run) -> None:
        job = job_service.enqueue(
            session,
            project_id=run.project_id,
            kind=RUN_JOB_KIND,
            payload={"run_id": str(run.id)},
        )
        run.job_id = job.id

    async def list_answers(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        start: int,
        limit: int,
    ) -> list[CaseAnswers]:
        """Return the answers to some of a run's cases, from a position."""
        run = await self._find(session, project_id, run_id)
        found = {
            case.id: CaseAnswers(case, ([], []))
            for case in await session.scalars(
                select(TestCase)
                .where(
                    TestCase.dataset_version_id == run.dataset_version_id,
                    TestCase.position >= start,
                )
                .order_by(TestCase.position)
                .limit(limit)
            )
        }
        for result, position in await session.execute(
            select(Result, RunVersion.position)
            .join(RunVersion, RunVersion.id == Result.run_version_id)
            .where(Result.run_id == run_id, Result.test_case_id.in_(found))
            .order_by(Result.repeat)
        ):
            found[result.test_case_id].sides[position].append(result)
        return list(found.values())

    async def _find(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Run:
        query = (
            select(Run)
            .where(Run.id == run_id, Run.project_id == project_id)
            .execution_options(populate_existing=True)
        )
        run = await session.scalar(query.with_for_update() if lock else query)
        if run is None:
            raise APIError(404, "not_found")
        return run

    async def _pending(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Run:
        run = await self._find(session, project_id, run_id, lock=lock)
        if run.status is not RunStatus.PENDING:
            raise APIError(409, "run_already_started", "The run was started before")
        return run

    async def _ended(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> Run:
        run = await self._find(session, project_id, run_id, lock=lock)
        if run.status is RunStatus.PENDING:
            raise APIError(409, "run_not_started", "Start the run first")
        if run.status not in FINISHED:
            raise APIError(409, "run_is_running", "Wait for the run to stop first")
        return run

    @staticmethod
    async def _versions(
        session: AppSession, run_id: uuid.UUID
    ) -> Sequence[Row[tuple[RunVersion, PromptVersion]]]:
        """
        Return the versions that a run compares, the current one first. Raises a 404 if
        the run was deleted in the meantime.
        """
        rows = (
            await session.execute(
                select(RunVersion, PromptVersion)
                .join(PromptVersion, PromptVersion.id == RunVersion.prompt_version_id)
                .where(RunVersion.run_id == run_id)
                .order_by(RunVersion.position)
            )
        ).all()
        if not rows:
            raise APIError(404, "not_found")
        return rows

    async def _plan_rest(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        reuse_since: datetime,
    ) -> tuple[
        Run, Sequence[Row[tuple[RunVersion, PromptVersion]]], list[_Plan | None]
    ]:
        """
        Work out what an ended run still has to do. There's no plan for a version that
        has all its answers.
        """
        run = await self._ended(session, project_id, run_id)
        rows = await self._versions(session, run_id)
        plans = await self._plan(
            session,
            project_id,
            run.dataset_version_id,
            [version for _, version in rows],
            run.repeats,
            reuse_since=reuse_since if run.reuse_answers else None,
            resumed=[run_version for run_version, _ in rows],
        )
        # A run that ended otherwise only has to be marked as completed.
        if run.status is RunStatus.COMPLETED and not any(plans):
            raise APIError(409, "nothing_to_resume", "The run has every answer")
        return run, rows, plans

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
        repeated = aliased(RunVersion)
        for run_version, prompt, *version in await session.execute(
            # Without its messages, which can be long.
            select(
                RunVersion,
                Prompt,
                PromptVersion.number,
                PromptVersion.provider,
                PromptVersion.model,
                # False if there's no such run, or it was deleted.
                and_(
                    repeated.id.is_not(None),
                    or_(
                        repeated.provider != RunVersion.provider,
                        repeated.base_url.is_distinct_from(RunVersion.base_url),
                    ),
                ),
            )
            .join(Run, Run.id == RunVersion.run_id)
            .outerjoin(
                repeated,
                and_(
                    repeated.run_id == Run.repeated_from_id,
                    repeated.position == RunVersion.position,
                ),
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
        sides: Sequence[PromptVersion],
        repeats: int,
        *,
        reuse_since: datetime | None,
        resumed: Sequence[RunVersion] | None = None,
    ) -> list[_Plan | None]:
        """
        Work out what the current and the new version will do with a dataset
        version's cases, or None for a version that a resumed run already has every
        answer of. Raises a 422 that lists what would keep them from it.
        """
        measures = [
            await asyncio.to_thread(PromptMeasure, version.messages)
            for version in sides
        ]
        connections = [
            await session.scalar(
                select(Connection).where(
                    Connection.project_id == project_id,
                    Connection.name == version.provider,
                )
            )
            for version in sides
        ]
        call_keys = [
            (
                CallKeys(connection.provider, connection.base_url, version)
                if connection
                else None
            )
            for version, connection in zip(sides, connections, strict=True)
        ]
        run_id = resumed[0].run_id if resumed else None
        missing = [0] * len(sides)
        reused = [0] * len(sides)
        # How many saved answers are spoken for. Each serves only once.
        taken: Counter[bytes] = Counter()
        next_position = 0
        while cases := (
            await session.execute(
                select(TestCase.id, TestCase.position, TestCase.input)
                .where(
                    TestCase.dataset_version_id == dataset_version_id,
                    TestCase.position >= next_position,
                )
                .order_by(TestCase.position)
                .limit(CASES_AT_ONCE)
            )
        ).all():
            answered = {}
            if run_id is not None:
                answered = await self._count_answers(
                    session, run_id, [case.id for case in cases]
                )
            needed = [
                (
                    case.position,
                    case.input,
                    [
                        repeats - answered.get((side, case.id), 0)
                        for side in range(len(sides))
                    ],
                    [0] * len(sides),
                )
                for case in cases
            ]
            for _, _, counts, _ in needed:
                missing = [
                    total + count for total, count in zip(missing, counts, strict=True)
                ]
            if reuse_since is not None:
                keys = await asyncio.to_thread(_find_keys, call_keys, cases)
                saved = await saved_answer_service.count(
                    session,
                    project_id,
                    {key for row in keys for key in row if key},
                    since=reuse_since,
                    run_id=run_id,
                )
                for (_, _, counts, reusing), row in zip(needed, keys, strict=True):
                    # The versions take turns, as they do when the run is carried out.
                    for turn, side in product(range(repeats), range(len(sides))):
                        key = row[side]
                        if (
                            turn < counts[side] + reusing[side]
                            and key in saved
                            and taken[key] < saved[key]
                        ):
                            taken[key] += 1
                            reusing[side] += 1
                            counts[side] -= 1
                    reused = [
                        total + count
                        for total, count in zip(reused, reusing, strict=True)
                    ]
            await asyncio.to_thread(_measure, measures, needed)
            next_position = cases[-1].position + 1

        chosen = [
            (
                await self._plan_version(
                    session,
                    project_id,
                    version,
                    connections[side],
                    measures[side],
                    reused_answers=reused[side],
                    resumed=None if resumed is None else resumed[side],
                )
                if resumed is None or missing[side]
                else None
            )
            for side, version in enumerate(sides)
        ]
        problems = [
            {"field": name, **_as_fields(problem)}
            for name, plan in zip(SIDES, chosen, strict=True)
            if isinstance(plan, list)
            for problem in plan
        ]
        if problems:
            raise APIError(
                422, "invalid_run", "The run can't start as it is", errors=problems
            )
        return chosen

    @staticmethod
    async def _count_answers(
        session: AppSession, run_id: uuid.UUID, case_ids: Sequence[uuid.UUID]
    ) -> dict[tuple[int, uuid.UUID], int]:
        """Count a run's answers by version, as its position, and case."""
        rows = await session.execute(
            select(RunVersion.position, Result.test_case_id, func.count())
            .join(RunVersion, RunVersion.id == Result.run_version_id)
            .where(
                Result.run_id == run_id,
                Result.test_case_id.in_(case_ids),
                Result.error.is_(None),
            )
            .group_by(RunVersion.position, Result.test_case_id)
        )
        return {(side, case_id): count for side, case_id, count in rows}

    async def _plan_version(
        self,
        session: AppSession,
        project_id: uuid.UUID,
        version: PromptVersion,
        connection: Connection | None,
        measure: PromptMeasure,
        *,
        reused_answers: int,
        resumed: RunVersion | None,
    ) -> _Plan | list[RunProblem]:
        """Return one version's plan, or what's wrong with it."""
        problems = measure.problems()
        if connection is None:
            problems.append(
                RunProblem(
                    RunProblemType.CONNECTION_NOT_FOUND,
                    f"The project has no connection named {version.provider} any more",
                )
            )
            return problems

        if resumed is not None and (connection.provider, connection.base_url) != (
            resumed.provider,
            resumed.base_url,
        ):
            raise APIError(
                409,
                "connection_changed",
                "The connection leads somewhere else now, and one run can't mix answers "
                "from two places",
                connection=connection.name,
            )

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
            return problems
        estimate = await asyncio.to_thread(
            measure.estimate,
            price,
            past_output_tokens=await self._past_output_tokens(
                session, version.id, connection
            ),
            max_output_tokens=settings.max_output_tokens,
        )
        return _Plan(connection, estimate, reused_answers)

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
                Result.reused_from_id.is_(None),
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
    measures: Sequence[PromptMeasure],
    cases: Sequence[tuple[int, dict[str, Any], Sequence[int], Sequence[int]]],
) -> None:
    """Measure cases, each with how many answers to buy and to reuse for each side."""
    for position, values, needed, reusing in cases:
        for measure, answers, reused in zip(measures, needed, reusing, strict=True):
            if answers or reused:
                measure.add(position, values, answers, reused)


def _find_keys(
    call_keys: Sequence[CallKeys | None],
    cases: Sequence[Row[tuple[uuid.UUID, int, dict[str, Any]]]],
) -> list[list[bytes | None]]:
    """Return the key of each case's call, for each side."""
    return [[keys and keys.find(case.input) for keys in call_keys] for case in cases]


def _remaining_cost(run: Run, plans: Sequence[_Plan | None]) -> RemainingCost:
    expected = _total(plans)
    spent = run.actual_cost_usd + run.unreported_cost_usd
    cap = run.spending_cap_usd
    if run.has_default_cap:
        cap = max(cap, spent + _default_cap(expected))
    return RemainingCost(
        answers=sum(
            plan.estimate.answers + plan.reused_answers for plan in plans if plan
        ),
        reused_answers=sum(plan.reused_answers for plan in plans if plan),
        expected_usd=expected,
        spending_cap_usd=cap,
        # With as many decimal places as a request can have.
        lowest_cap_usd=(spent + expected).quantize(Decimal("1e-6"), ROUND_UP),
    )


def _total(plans: Sequence[_Plan | None]) -> Decimal:
    return sum((plan.estimate.cost_usd for plan in plans if plan), Decimal(0))


def _default_cap(expected: Decimal) -> Decimal:
    cap = (expected * DEFAULT_CAP_FACTOR).quantize(SMALLEST_DEFAULT_CAP, ROUND_UP)
    # With as many decimal places as the database gives back.
    return max(cap, SMALLEST_DEFAULT_CAP).quantize(Decimal("1e-9"))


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
