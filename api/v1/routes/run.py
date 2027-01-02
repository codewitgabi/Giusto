import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.sse import EventSourceResponse

from api.database import AppSession, get_db
from api.response import SuccessResponse, success_response
from api.v1.dependencies import (
    ProjectAccess,
    current_project,
    owned_project,
    project_access,
)
from api.v1.models import Project, Run
from api.v1.schemas.common import MAX_INTEGER
from api.v1.schemas.run import (
    AnswerPage,
    CaseAnswersOut,
    RemainingCostOut,
    ResultOut,
    RunResume,
    RunStart,
    InvalidRunResponse,
    RunCreate,
    RunOut,
    RunPage,
    RunProgress,
    RunRepeat,
    RunVersionOut,
    RunWarning,
)
from api.v1.services.run import (
    CaseAnswers,
    RunCursor,
    RunDetails,
    RunSetup,
    RunSide,
    run_service,
)
from api.v1.services.run_progress import run_progress_service
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}/runs", tags=["Runs"])

# The fewest that can lead to a ship verdict.
ENOUGH_CASES = 50

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _to_version_out(side: RunSide) -> RunVersionOut:
    planned = side.run_version
    return RunVersionOut(
        prompt_id=side.prompt.id,
        prompt_name=side.prompt.name,
        prompt_version_id=planned.prompt_version_id,
        number=side.number,
        connection=side.connection,
        model=side.model,
        estimated_reused_answers=planned.estimated_reused_answers,
        estimated_input_tokens=planned.estimated_input_tokens,
        estimated_output_tokens=planned.estimated_output_tokens,
        output_basis=planned.output_basis,
        estimated_cost_usd=planned.estimated_cost_usd,
        highest_cost_usd=planned.highest_cost_usd,
    )


def _to_run_out(details: RunDetails) -> RunOut:
    run = details.run
    warnings = []
    if details.case_count < ENOUGH_CASES:
        warnings.append(RunWarning.TOO_FEW_CASES)
    if run.spending_cap_usd < run.estimated_cost_usd:
        warnings.append(RunWarning.CAP_BELOW_EXPECTED_COST)
    if any(side.connection_changed for side in details.sides):
        warnings.append(RunWarning.CONNECTION_CHANGED)
    current, new = map(_to_version_out, details.sides)
    return RunOut(
        id=run.id,
        repeated_from_id=run.repeated_from_id,
        status=run.status,
        cancelling=run.is_cancelling,
        stop_reason=run.stop_reason,
        dataset_id=details.dataset.id,
        dataset_name=details.dataset.name,
        dataset_version_id=run.dataset_version_id,
        dataset_number=details.dataset_number,
        case_count=details.case_count,
        repeats=run.repeats,
        parallel_calls=run.parallel_calls,
        reuse_answers=run.reuse_answers,
        max_average_cost_usd=run.max_average_cost_usd,
        max_p95_latency_ms=run.max_p95_latency_ms,
        spending_cap_usd=run.spending_cap_usd,
        estimated_cost_usd=run.estimated_cost_usd,
        actual_cost_usd=run.actual_cost_usd,
        unreported_cost_usd=run.unreported_cost_usd,
        current=current,
        new=new,
        warnings=warnings,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


def _to_answers_out(answers: CaseAnswers) -> CaseAnswersOut:
    case = answers.case
    current, new = (
        [ResultOut.model_validate(result) for result in side] for side in answers.sides
    )
    return CaseAnswersOut(
        case_id=case.id,
        position=case.position,
        input=case.input,
        expected=case.expected,
        current=current,
        new=new,
    )


def _to_text(cursor: RunCursor) -> str:
    microseconds = (cursor.created_at - _EPOCH) // timedelta(microseconds=1)
    return f"{microseconds}_{cursor.run_id.hex}"


def _to_cursor(text: str) -> RunCursor:
    microseconds, run_id = text.split("_")
    created_at = _EPOCH + timedelta(microseconds=int(microseconds))
    return RunCursor(created_at, uuid.UUID(run_id))


@router.post(
    "",
    status_code=201,
    summary="Set up a run and see its expected cost",
    responses={422: {"model": InvalidRunResponse, "description": "Invalid run"}},
)
async def create_run(
    body: RunCreate,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunOut]:
    """
    Saves a run that compares two prompt versions on a dataset version. It calls no
    model and costs nothing.
    """
    details = await run_service.create(
        session, project.id, RunSetup(**body.model_dump())
    )
    return success_response("Run set up", _to_run_out(details))


@router.get("", summary="List a project's runs, newest first")
async def list_runs(
    before: Annotated[
        str | None,
        Query(
            pattern=r"^[0-9]{1,16}_[0-9a-f]{32}$",
            description="`nextBefore` of the page before.",
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunPage]:
    found, next_before = await run_service.list_page(
        session,
        project.id,
        before=None if before is None else _to_cursor(before),
        limit=limit,
    )
    return success_response(
        "Runs found",
        RunPage(
            runs=[_to_run_out(d) for d in found],
            next_before=None if next_before is None else _to_text(next_before),
        ),
    )


@router.get("/{run_id}", summary="Get a run")
async def get_run(
    run_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunOut]:
    details = await run_service.get(session, project.id, run_id)
    return success_response("Run found", _to_run_out(details))


@router.post(
    "/{run_id}/start",
    summary="Start a run, which costs money",
    responses={422: {"model": InvalidRunResponse, "description": "Invalid run"}},
)
async def start_run(
    run_id: uuid.UUID,
    body: RunStart,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunOut]:
    """
    Asks the models for every answer, in the background. It answers 409
    `estimate_changed`, with the new `estimated_cost_usd` and `spending_cap_usd`, if the
    run is now expected to cost more than what was confirmed, and `connection_changed`
    if a connection leads to another provider or address than when the run was last
    shown. Show the run again, and start it if that's fine.
    """
    details = await run_service.start(
        session, project.id, run_id, body.confirmed_cost_usd
    )
    return success_response("Run started", _to_run_out(details))


@router.post(
    "/{run_id}/repeat",
    status_code=201,
    summary="Set up a past run again",
    responses={422: {"model": InvalidRunResponse, "description": "Invalid run"}},
)
async def repeat_run(
    run_id: uuid.UUID,
    body: RunRepeat = RunRepeat(),
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunOut]:
    """
    Saves a new run with the same test cases, prompt versions, and limits. It costs
    nothing until it's started, and then gets new answers unless you choose otherwise.
    The warning `connection_changed` means that its answers can come from another
    place than the past run's.
    """
    details = await run_service.repeat(
        session, project.id, run_id, reuse_answers=body.reuse_answers
    )
    return success_response("Run set up", _to_run_out(details))


@router.post("/{run_id}/cancel", summary="Cancel a run")
async def cancel_run(
    run_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunOut]:
    """
    Starts no more calls. The ones underway are paid for, so they're still saved, and
    until then the run is `cancelling`. It can be resumed afterwards.
    """
    details = await run_service.cancel(session, project.id, run_id)
    return success_response("Run cancelled", _to_run_out(details))


@router.get(
    "/{run_id}/remaining",
    summary="See what resuming a run is expected to cost",
    responses={422: {"model": InvalidRunResponse, "description": "Invalid run"}},
)
async def get_remaining_cost(
    run_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RemainingCostOut]:
    """It calls no model and costs nothing."""
    rest = await run_service.remaining_cost(session, project.id, run_id)
    return success_response(
        "Cost estimated",
        RemainingCostOut(
            answers=rest.answers,
            reused_answers=rest.reused_answers,
            estimated_cost_usd=rest.expected_usd,
            spending_cap_usd=rest.spending_cap_usd,
            lowest_cap_usd=rest.lowest_cap_usd,
        ),
    )


@router.post(
    "/{run_id}/resume",
    summary="Resume a run that ended, which costs money",
    responses={422: {"model": InvalidRunResponse, "description": "Invalid run"}},
)
async def resume_run(
    run_id: uuid.UUID,
    body: RunResume,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[RunOut]:
    """
    Asks only for the answers that are missing or failed. It answers 409
    `estimate_changed` if they're now expected to cost more than what was confirmed,
    `spending_cap_too_low` with the `lowest_cap_usd` if the cap leaves no room for them,
    and `connection_changed` if they would come from another place.
    """
    details = await run_service.resume(session, project.id, run_id, **body.model_dump())
    return success_response("Run resumed", _to_run_out(details))


@router.get("/{run_id}/answers", summary="List a run's answers, case by case")
async def list_answers(
    run_id: uuid.UUID,
    start: Annotated[
        int, Query(ge=0, le=MAX_INTEGER, description="The first case's position.")
    ] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[AnswerPage]:
    """While the run isn't finished, some answers are missing."""
    found = await run_service.list_answers(
        session, project.id, run_id, start=start, limit=limit + 1
    )
    page = found[:limit]
    return success_response(
        "Answers found",
        AnswerPage(
            cases=[_to_answers_out(answers) for answers in page],
            next_start=found[limit].case.position if len(found) > limit else None,
        ),
    )


@router.delete("/{run_id}", summary="Delete a run and its results")
async def remove_run(
    run_id: uuid.UUID,
    project: Project = Depends(owned_project),
    session: AppSession = Depends(get_db),
) -> SuccessResponse[None]:
    """Refused while it's running."""
    await run_service.remove(session, project.id, run_id)
    return success_response("Run deleted", None)


async def find_run(
    run_id: uuid.UUID,
    project: Project = Depends(current_project),
    session: AppSession = Depends(get_db),
) -> Run:
    """
    Return the run in the route's path, or answer 404 while that's still
    possible: once a stream has started, its status code can't change.
    """
    run = await run_progress_service.find_run(session, project.id, run_id)
    if run is None:
        raise APIError(404, "not_found")
    # FastAPI keeps the session until the stream ends, which can take hours.
    # Closing it gives its database connection back now.
    await session.close()
    return run


async def follow_run(
    run: Run = Depends(find_run),
    find_project: ProjectAccess = Depends(project_access),
) -> AsyncIterator[AsyncGenerator[RunProgress]]:
    """
    Provide a run's updates, and close them after the response. FastAPI doesn't
    close the route's own generator if the client leaves at the wrong moment.
    """

    async def is_allowed(session: AppSession) -> bool:
        try:
            await find_project(session)
        except APIError:
            return False
        return True

    updates = run_progress_service.watch(run.project_id, run.id, is_allowed)
    async with aclosing(updates):
        yield updates


@router.get(
    "/{run_id}/progress",
    summary="Follow a run's progress as it happens",
    response_class=EventSourceResponse,
)
async def watch_run_progress(
    updates: AsyncGenerator[RunProgress] = Depends(follow_run),
) -> AsyncIterator[RunProgress]:
    """
    Sends the current progress, then every change, as server-sent events. Close
    the connection when `finished` is true, or the browser will reconnect.
    """
    async for progress in updates:
        yield progress
