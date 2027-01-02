"""
Carries out a run: asks for each answer that isn't saved yet, several at a time.

One job carries out a whole run, so that one place decides how many calls are
underway and what they may cost. If its worker dies, the job runs again and goes on
from the answers that were saved.
"""

import asyncio
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import zip_longest
from typing import Any

from sqlalchemy import (
    and_,
    case as sql_case,
    func,
    null,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    TimeoutError as PoolTimeoutError,
)

from api.database import AppSession, db
from api.v1.models import (
    Job,
    JobStatus,
    PromptVersion,
    Result,
    Run,
    RunStatus,
    RunStopReason,
    RunVersion,
    TestCase,
)
from api.v1.models.base import utc_now
from api.v1.schemas.common import MAX_INTEGER
from api.v1.services.connection import connection_service
from api.v1.services.jobs import JobPaused, job_service
from api.v1.services.model_price import model_price_service
from api.v1.services.prompt_template import fill
from api.v1.services.providers import (
    Access,
    Answer,
    ErrorCode,
    Message,
    ModelCall,
    ModelSettings,
    Price,
    ProviderError,
    Tokens,
    provider_service,
)
from api.v1.services.run import RUN_JOB_KIND
from api.v1.services.run_progress import run_progress_service
from api.v1.services.saved_answers import (
    CallKeys,
    MissingAnswer,
    saved_answer_service,
)
from api.v1.utils.encryption import DecryptionError
from api.v1.utils.logger import get_logger
from api.v1.utils.text import storable

logger = get_logger("run_execution")

# The waits before the first, second, and third retry of a call, give or take half.
RETRY_WAITS_SECONDS = (2, 10, 40)
# The longest to wait when a provider asks for it.
LONGEST_WAIT_SECONDS = 300
# With this many failures and no answer in between, the rest would fail too.
FAILURES_IN_A_ROW = 20

# How often to look whether the run was cancelled, or its price, key, or connection
# changed.
CHECK_SECONDS = 5
# How long to keep trying the database, so that a short problem there doesn't lose
# answers that are paid for.
DATABASE_SECONDS = 30
CUT_OFF_SECONDS = 5
ANNOUNCE_SECONDS = 0.5
CASES_AT_ONCE = 200

# These fail every other call in the same way.
_STOPPING = {
    ErrorCode.KEY_REFUSED,
    ErrorCode.OUT_OF_CREDIT,
    ErrorCode.MODEL_NOT_FOUND,
    ErrorCode.UNSUPPORTED_SETTING,
    ErrorCode.ADDRESS_NOT_ALLOWED,
}

# After these the provider may have done the work, and want to be paid for it.
_MAYBE_PAID = {ErrorCode.TIMED_OUT, ErrorCode.UNREADABLE_ANSWER}


class _Gate:
    """
    Limits the calls to one connection. Each time the provider says there are too
    many, all of them wait and fewer are let through afterwards. Successful calls
    slowly raise the limit again.
    """

    def __init__(self, limit: int) -> None:
        self._highest = limit
        self._limit = limit
        self._active = 0
        self._successes = 0
        self._opens_at = 0.0
        self._is_open = False
        self._changed = asyncio.Event()

    async def __aenter__(self) -> int:
        """Wait for a place, and return how many there were."""
        while True:
            closed_for = self._opens_at - _now()
            if closed_for <= 0 and self._active < self._limit:
                self._active += 1
                return self._limit
            await _wait(self._changed, closed_for if closed_for > 0 else None)

    async def __aexit__(self, *_: object) -> None:
        self._active -= 1
        self._notify()

    def slow_down(self, seconds: float) -> None:
        if self._is_open:
            return
        # The calls that were already underway tell nothing new.
        if self._opens_at <= _now():
            self._limit = max(1, self._limit // 2)
        self._successes = 0
        self._opens_at = max(self._opens_at, _now() + seconds)

    def speed_up(self) -> None:
        self._successes += 1
        if self._successes >= self._limit and self._limit < self._highest:
            self._limit += 1
            self._successes = 0
            self._notify()

    def open(self) -> None:
        """Let everyone through, as they only have to notice that the run stopped."""
        self._is_open = True
        self._opens_at = 0
        self._limit = MAX_INTEGER
        self._notify()

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()


@dataclass(slots=True)
class _Side:
    """One of the versions that the run compares."""

    run_version: RunVersion
    prompt: PromptVersion
    keys: CallKeys
    gate: _Gate
    # Whether every answer was saved before, so that it needs no connection or price.
    is_complete: bool
    # The expected length of an answer, until there are some to go by.
    planned: Tokens
    # The length of the answers so far, and how many of them have one.
    measured: Tokens
    measured_count: int
    # Set by each check.
    access: Access = field(init=False, repr=False)
    price: Price = field(init=False)
    # What an answer is expected to cost at the current price.
    expected_cost: Decimal = field(init=False)

    def expect(self) -> None:
        """Work out the expected cost again, for a new price or answer."""
        length = self.planned
        if self.measured_count:
            length = _share(self.measured, self.measured_count)
        self.expected_cost = self.price.cost(length)


class _Execution:
    """Carries out one run, once, for as long as it belongs to this job."""

    def __init__(self, run: Run, sides: list[_Side]) -> None:
        self._run = run
        # Someone may end and resume the run while this worker can't be reached.
        self._job_id = run.job_id
        self._sides = sides
        self._spent = run.actual_cost_usd
        self._unreported = run.unreported_cost_usd
        # The expected cost of calls that were cut off while the provider worked.
        self._cut_off = Decimal(0)
        self._paused = False
        self._cancelled = False
        # Whether the run stopped before every answer was saved.
        self._left_out = False
        # The calls that haven't ended, including those waiting to be tried again.
        self._active: dict[asyncio.Task, _Side] = {}
        self._one_ended = asyncio.Event()
        # No call starts once this is set. The reason is for whoever started the run,
        # and there's none if someone else already ended it.
        self._stopped = asyncio.Event()
        self._reason: RunStopReason | None = None
        self._failures = 0
        self._saving = asyncio.Lock()
        self._check_at = 0.0
        self._announce_at = 0.0

    async def carry_out(self) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                async for side, case, repeat in self._missing():
                    if not await self._may_start(side):
                        self._left_out = True
                        break
                    task = group.create_task(self._answer(side, case, repeat))
                    self._active[task] = side
                    task.add_done_callback(self._note_end)
                # Calls that are tried again need the current key and price too.
                while self._active and not self._stopped.is_set():
                    await self._wait_for_end()
        except ExceptionGroup as errors:
            # The others were cancelled because of it.
            raise errors.exceptions[0] from None
        finally:
            if self._cut_off:
                await self._save_cut_off()
        if self._paused:
            raise JobPaused
        await self._finish()

    def pause(self) -> None:
        """Start no more calls, and leave the rest of the run to another worker."""
        if not self._stopped.is_set():
            self._paused = True
            self._stop(None)

    async def _missing(self) -> AsyncIterator[tuple[_Side, TestCase, int]]:
        """
        Yield each answer that isn't saved. Both versions answer a case at about the
        same time, so a slow hour at a provider affects both.
        """
        next_position = 0
        while True:
            cases, saved = await _persist(lambda: self._read_cases(next_position))
            if not cases:
                return
            next_position = cases[-1].position + 1
            if self._run.reuse_since is not None:
                # A run that reuses everything makes no calls, which check it too.
                await self._check_if_due()
                if self._stopped.is_set():
                    self._left_out = True
                    return
                saved = await self._reuse(cases, saved)
            for case in cases:
                for repeat in range(self._run.repeats):
                    for side in self._sides:
                        if (case.id, side.run_version.id, repeat) not in saved:
                            yield side, case, repeat

    async def _read_cases(
        self, start: int
    ) -> tuple[list[TestCase], set[tuple[uuid.UUID, uuid.UUID, int]]]:
        """Return some of the cases, and which of their answers are saved."""
        async with db.session() as session:
            cases = list(
                await session.scalars(
                    select(TestCase)
                    .where(
                        TestCase.dataset_version_id == self._run.dataset_version_id,
                        TestCase.position >= start,
                    )
                    .order_by(TestCase.position)
                    .limit(CASES_AT_ONCE)
                )
            )
            return cases, await self._read_saved(session, cases)

    async def _read_saved(
        self, session: AppSession, cases: list[TestCase]
    ) -> set[tuple[uuid.UUID, uuid.UUID, int]]:
        rows = await session.execute(
            select(Result.test_case_id, Result.run_version_id, Result.repeat).where(
                Result.run_id == self._run.id,
                Result.test_case_id.in_([case.id for case in cases]),
            )
        )
        return {tuple(row) for row in rows}

    async def _reuse(
        self, cases: list[TestCase], saved: set[tuple[uuid.UUID, uuid.UUID, int]]
    ) -> set[tuple[uuid.UUID, uuid.UUID, int]]:
        """
        Use the project's answers to the same calls, and return which are saved now.
        """

        def find_missing() -> list[MissingAnswer]:
            missing = []
            for case in cases:
                answers = [
                    [
                        MissingAnswer(key, side.run_version.id, case.id, repeat)
                        for repeat in range(self._run.repeats)
                        if (case.id, side.run_version.id, repeat) not in saved
                    ]
                    for side in self._sides
                    if (key := side.keys.find(case.input)) is not None
                ]
                # The versions take turns, as they did when the cost was estimated.
                for turn in zip_longest(*answers):
                    missing += [answer for answer in turn if answer is not None]
            return missing

        missing = await asyncio.to_thread(find_missing)
        if not missing:
            return saved

        async def reuse() -> set[tuple[uuid.UUID, uuid.UUID, int]]:
            async with db.session() as session:
                await saved_answer_service.reuse(session, self._run, missing)
                return await self._read_saved(session, cases)

        try:
            now_saved = await _persist(reuse)
        except IntegrityError:
            # The project was deleted, and the run with it.
            self._stop(None)
            return saved
        if len(now_saved) > len(saved):
            await self._announce()
        return now_saved

    async def _may_start(self, side: _Side) -> bool:
        """Wait until another call may start. False means that none will."""
        while True:
            await self._check_if_due()
            if self._stopped.is_set():
                return False
            if len(self._active) < self._run.parallel_calls:
                underway = sum(
                    (other.expected_cost for other in self._active.values()),
                    Decimal(0),
                )
                spent = self._spent + self._unreported
                if spent + underway + side.expected_cost <= self._run.spending_cap_usd:
                    return True
                if not self._active:
                    self._stop(RunStopReason.SPENDING_CAP_REACHED)
                    return False
            # Calls that end can cost less than expected, so look again then.
            await self._wait_for_end()

    async def _wait_for_end(self) -> None:
        """Wait for a call to end, while checking what has changed from time to time."""
        self._one_ended.clear()
        await _wait(self._one_ended, max(self._check_at - _now(), 0))
        await self._check_if_due()

    async def _check_if_due(self) -> None:
        """Read what can change during a run, and stop if it can't go on."""
        if _now() < self._check_at or self._stopped.is_set():
            return

        async def read() -> RunStopReason | None:
            async with db.session() as session:
                row = (
                    await session.execute(
                        select(Run.status, Run.job_id, Run.is_cancelling).where(
                            Run.id == self._run.id
                        )
                    )
                ).one_or_none()
                if (
                    row is None
                    or row.status is not RunStatus.RUNNING
                    or row.job_id != self._job_id
                ):
                    self._stop(None)
                    return None
                if row.is_cancelling:
                    self._cancel()
                    return None
                for side in self._sides:
                    if side.is_complete:
                        continue
                    if reason := await self._read_side(session, side):
                        return reason
            return None

        if reason := await _persist(read):
            self._stop(reason)
        self._check_at = _now() + CHECK_SECONDS

    async def _read_side(
        self, session: AppSession, side: _Side
    ) -> RunStopReason | None:
        project_id, name = self._run.project_id, side.prompt.provider
        # Read before the connection, as removing that removes its prices too.
        price = await model_price_service.find(
            session, project_id, name, side.prompt.model
        )
        try:
            access = await connection_service.read(session, project_id, name)
        except DecryptionError:
            return RunStopReason.KEY_UNREADABLE
        planned = side.run_version
        if access is None or (access.provider, access.base_url) != (
            planned.provider,
            planned.base_url,
        ):
            return RunStopReason.CONNECTION_CHANGED
        if price is None:
            return RunStopReason.PRICE_MISSING
        side.access, side.price = access, price
        side.expect()
        return None

    async def _answer(self, side: _Side, case: TestCase, repeat: int) -> None:
        call = ModelCall(
            model=side.prompt.model,
            messages=[
                Message(
                    role=message["role"], content=fill(message["content"], case.input)
                )
                for message in side.prompt.messages
            ],
            settings=ModelSettings(**side.prompt.settings),
        )
        outcome = await self._call(side, call)
        if outcome is None:
            self._left_out = True
        else:
            await self._save(side, case, repeat, outcome)

    async def _call(self, side: _Side, call: ModelCall) -> Answer | ErrorCode | None:
        """
        Call the model, trying again after temporary errors. None means that the run
        stopped first, so the answer is still missing.
        """
        retries = 0
        while True:
            async with side.gate as calls_allowed:
                if self._stopped.is_set():
                    return None
                try:
                    answer = await provider_service.call(call, side.access)
                except ProviderError as caught:
                    error = caught
                except asyncio.CancelledError:
                    self._cut_off += side.expected_cost
                    raise
                else:
                    side.gate.speed_up()
                    return answer
                if error.code in _STOPPING:
                    self._stop(RunStopReason(error.code.value))
                    return None
                wait = RETRY_WAITS_SECONDS[min(retries, len(RETRY_WAITS_SECONDS) - 1)]
                wait *= random.uniform(0.5, 1.5)
                if error.retry_after_seconds:
                    asked = min(error.retry_after_seconds, LONGEST_WAIT_SECONDS)
                    wait = max(wait, asked)
                limited = error.code is ErrorCode.RATE_LIMITED
                if limited:
                    side.gate.slow_down(wait)
            if error.code in _MAYBE_PAID:
                async with self._saving:
                    await _persist(
                        lambda: self._write(None, unreported=side.expected_cost)
                    )
            # A call isn't at fault if it was refused for being one of too many. This
            # ends, as each time fewer are allowed until there are answers again.
            if not limited or calls_allowed == 1:
                if not error.retryable or retries == len(RETRY_WAITS_SECONDS):
                    return error.code
                retries += 1
            await _wait(self._stopped, wait)

    async def _save(
        self, side: _Side, case: TestCase, repeat: int, outcome: Answer | ErrorCode
    ) -> None:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "project_id": self._run.project_id,
            "run_id": self._run.id,
            "run_version_id": side.run_version.id,
            "dataset_version_id": self._run.dataset_version_id,
            "test_case_id": case.id,
            "repeat": repeat,
            "call_key": side.keys.find(case.input),
            "created_at": utc_now(),
        }
        cost = tokens = None
        if isinstance(outcome, Answer):
            tokens = _believable(outcome.tokens)
            cost = _cost(side.price, tokens)
            values |= {
                "answer": storable(outcome.text),
                "stop_reason": outcome.stop_reason,
                "model": storable(outcome.model)[:200],
                "latency_ms": outcome.latency_ms,
                "input_tokens": tokens and tokens.input,
                "output_tokens": tokens and tokens.output,
                "cost_usd": cost,
            }
        else:
            values["error"] = outcome.value

        is_unreported = isinstance(outcome, Answer) and cost is None
        unreported = side.expected_cost if is_unreported else Decimal(0)
        # One at a time, so that a run needs few database connections.
        async with self._saving:
            try:
                await _persist(
                    lambda: self._write(
                        values, cost=cost or Decimal(0), unreported=unreported
                    )
                )
            except IntegrityError:
                # The project was deleted, and the run with it.
                self._stop(None)
                return
        self._note_outcome(side, outcome, tokens)
        await self._announce()

    async def _write(
        self,
        values: dict[str, Any] | None,
        *,
        cost: Decimal = Decimal(0),
        unreported: Decimal = Decimal(0),
    ) -> None:
        """Save a result, if there's one, and add what was paid to the run's costs."""
        async with db.session() as session:
            if values is not None:
                saved_id = await session.scalar(
                    insert(Result)
                    .values(values)
                    .on_conflict_do_nothing()
                    .returning(Result.id)
                )
                # If another worker saved this answer first, ours was still paid for.
                if saved_id is None and await session.get(Result, values["id"]):
                    # It was saved by an earlier try, whose confirmation got lost.
                    return
            row = (
                await session.execute(
                    update(Run)
                    .where(Run.id == self._run.id)
                    .values(
                        actual_cost_usd=Run.actual_cost_usd + cost,
                        unreported_cost_usd=Run.unreported_cost_usd + unreported,
                    )
                    .returning(
                        Run.actual_cost_usd,
                        Run.unreported_cost_usd,
                        Run.is_cancelling,
                        Run.job_id,
                    )
                )
            ).one_or_none()
            await session.commit()
        if row is not None:
            self._spent, self._unreported, is_cancelling, job_id = row
            if job_id != self._job_id:
                self._cancelled = False
                self._stop(None)
            elif is_cancelling:
                self._cancel()

    async def _save_cut_off(self) -> None:
        # Briefly, as the worker may be shutting down.
        try:
            async with asyncio.timeout(CUT_OFF_SECONDS):
                await self._write(None, unreported=self._cut_off)
        except (DBAPIError, PoolTimeoutError, OSError):
            logger.warning(
                "Couldn't save the cost of calls that were cut off",
                extra={"run_id": str(self._run.id)},
            )

    def _note_outcome(
        self, side: _Side, outcome: Answer | ErrorCode, tokens: Tokens | None
    ) -> None:
        if not isinstance(outcome, Answer):
            self._failures += 1
            if self._failures >= FAILURES_IN_A_ROW:
                self._stop(RunStopReason.TOO_MANY_FAILURES)
            return
        self._failures = 0
        if tokens is not None:
            side.measured = Tokens(
                input=side.measured.input + tokens.input,
                output=side.measured.output + tokens.output,
            )
            side.measured_count += 1
            side.expect()

    def _note_end(self, task: asyncio.Task) -> None:
        del self._active[task]
        self._one_ended.set()

    def _cancel(self) -> None:
        if not self._stopped.is_set():
            self._cancelled = True
            self._stop(None)

    def _stop(self, reason: RunStopReason | None) -> None:
        """Start no more calls. The ones underway are paid for, so they may end."""
        if self._stopped.is_set():
            return
        self._reason = reason
        self._stopped.set()
        self._one_ended.set()
        for side in self._sides:
            side.gate.open()

    async def _announce(self) -> None:
        if _now() >= self._announce_at:
            self._announce_at = _now() + ANNOUNCE_SECONDS
            await run_progress_service.announce(self._run.id)

    async def _finish(self) -> None:
        if self._stopped.is_set() and self._reason is None and not self._cancelled:
            return
        status, reason = RunStatus.COMPLETED, None
        # It can stop when only its last calls are left, and still get every answer.
        if self._left_out or self._reason is RunStopReason.TOO_MANY_FAILURES:
            status = RunStatus.CANCELLED if self._cancelled else RunStatus.FAILED
            reason = self._reason

        async def save() -> None:
            async with db.session() as session:
                await session.execute(
                    update(Run)
                    .where(
                        Run.id == self._run.id,
                        Run.job_id == self._job_id,
                        Run.status == RunStatus.RUNNING,
                    )
                    .values(
                        status=status,
                        is_cancelling=False,
                        stop_reason=reason,
                        finished_at=utc_now(),
                    )
                )
                await session.commit()

        await _persist(save)
        logger.info(
            "Run ended",
            extra={
                "run_id": str(self._run.id),
                "status": status,
                "stop_reason": reason,
            },
        )
        await run_progress_service.announce(self._run.id)


class RunExecutionService:
    def __init__(self) -> None:
        self._executions: set[_Execution] = set()

    async def carry_out(self, run_id: uuid.UUID, job_id: uuid.UUID) -> None:
        """
        Get a run's missing answers. Does nothing unless this job has it. Raises
        ``JobPaused`` if the worker is stopping.
        """
        async with db.session() as session:
            execution = await self._prepare(session, run_id, job_id)
        if execution is None:
            return
        self._executions.add(execution)
        try:
            await execution.carry_out()
        finally:
            self._executions.discard(execution)

    def pause_all(self) -> None:
        """Let this worker's calls end without starting more, before it stops."""
        for execution in self._executions:
            execution.pause()

    async def end_abandoned(self) -> None:
        """
        End the runs whose job gave up, as nothing else would, and the cancelled ones
        that no worker is carrying out any more.
        """
        async with db.session() as session:
            has_job = (
                select(Job.id)
                .where(
                    Job.id == Run.job_id,
                    or_(
                        Job.status == JobStatus.RUNNING,
                        and_(Job.status == JobStatus.QUEUED, ~Run.is_cancelling),
                    ),
                )
                .exists()
            )
            ended = list(
                await session.scalars(
                    update(Run)
                    .where(Run.status == RunStatus.RUNNING, ~has_job)
                    .values(
                        status=sql_case(
                            (Run.is_cancelling, RunStatus.CANCELLED.value),
                            else_=RunStatus.FAILED.value,
                        ),
                        stop_reason=sql_case(
                            (Run.is_cancelling, null()),
                            else_=RunStopReason.JOB_FAILED.value,
                        ),
                        is_cancelling=False,
                        finished_at=utc_now(),
                    )
                    .returning(Run.id)
                )
            )
            await session.commit()
        for run_id in ended:
            logger.warning(
                "Run ended, as no job carries it out", extra={"run_id": str(run_id)}
            )
            await run_progress_service.announce(run_id)

    async def _prepare(
        self, session: AppSession, run_id: uuid.UUID, job_id: uuid.UUID
    ) -> _Execution | None:
        run = await session.get(Run, run_id)
        if run is None or run.status is not RunStatus.RUNNING or run.job_id != job_id:
            return None
        answers = run.repeats * await session.scalar(
            select(func.count()).where(
                TestCase.dataset_version_id == run.dataset_version_id
            )
        )
        # What the answers that are already saved say about the cost.
        past = {
            row.run_version_id: row
            for row in await session.execute(
                select(
                    Result.run_version_id,
                    func.count().label("saved"),
                    func.coalesce(func.sum(Result.input_tokens), 0).label("input"),
                    func.coalesce(func.sum(Result.output_tokens), 0).label("output"),
                    func.count(Result.output_tokens).label("measured"),
                )
                .where(Result.run_id == run_id)
                .group_by(Result.run_version_id)
            )
        }
        sides = []
        # Versions with the same connection share its limit.
        gates: dict[str, _Gate] = {}
        for run_version, prompt in await session.execute(
            select(RunVersion, PromptVersion)
            .join(PromptVersion, PromptVersion.id == RunVersion.prompt_version_id)
            .where(RunVersion.run_id == run_id)
            .order_by(RunVersion.position)
        ):
            found = past.get(run_version.id)
            side = _Side(
                run_version=run_version,
                prompt=prompt,
                keys=CallKeys(run_version.provider, run_version.base_url, prompt),
                gate=gates.setdefault(prompt.provider, _Gate(run.parallel_calls)),
                is_complete=found is not None and found.saved == answers,
                planned=Tokens(
                    input=run_version.input_tokens_per_answer,
                    output=run_version.output_tokens_per_answer,
                ),
                measured=Tokens(
                    input=int(found.input) if found else 0,
                    output=int(found.output) if found else 0,
                ),
                measured_count=found.measured if found else 0,
            )
            sides.append(side)
        return _Execution(run, sides)


def _share(tokens: Tokens, count: int) -> Tokens:
    """Divide, rounding up."""
    return Tokens(input=-(-tokens.input // count), output=-(-tokens.output // count))


def _believable(tokens: Tokens | None) -> Tokens | None:
    """A custom service can report anything, even what the database can't hold."""
    if tokens is None:
        return None
    counts = (tokens.input, tokens.output)
    return tokens if all(0 <= count <= MAX_INTEGER for count in counts) else None


def _cost(price: Price, tokens: Tokens | None) -> Decimal | None:
    """Return an answer's cost, or None if its length isn't known and matters."""
    if tokens is not None:
        return price.cost(tokens)
    is_free = not (price.input_usd_per_million or price.output_usd_per_million)
    return Decimal(0) if is_free else None


def _now() -> float:
    return asyncio.get_running_loop().time()


async def _wait(event: asyncio.Event, seconds: float | None) -> None:
    """Wait for an event, but not longer than this."""
    try:
        async with asyncio.timeout(seconds):
            await event.wait()
    except TimeoutError:
        pass


async def _persist[T](step: Callable[[], Awaitable[T]]) -> T:
    """Use the database, trying again for a while if it can't be reached."""
    give_up_at = _now() + DATABASE_SECONDS
    while True:
        try:
            return await step()
        except IntegrityError:
            raise
        except (DBAPIError, PoolTimeoutError, OSError):
            if _now() >= give_up_at:
                raise
            await asyncio.sleep(1)


run_execution_service = RunExecutionService()


@job_service.handler(RUN_JOB_KIND)
async def carry_out_run(job: Job) -> None:
    await run_execution_service.carry_out(uuid.UUID(job.payload["run_id"]), job.id)


__all__ = ["run_execution_service"]
