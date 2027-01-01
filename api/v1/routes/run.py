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
from api.v1.schemas.run import (
    InvalidRunResponse,
    RunCreate,
    RunOut,
    RunPage,
    RunProgress,
    RunVersionOut,
    RunWarning,
)
from api.v1.services.run import RunCursor, RunDetails, RunSetup, RunSide, run_service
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
    current, new = map(_to_version_out, details.sides)
    return RunOut(
        id=run.id,
        status=run.status,
        dataset_id=details.dataset.id,
        dataset_name=details.dataset.name,
        dataset_version_id=run.dataset_version_id,
        dataset_number=details.dataset_number,
        case_count=details.case_count,
        repeats=run.repeats,
        parallel_calls=run.parallel_calls,
        max_average_cost_usd=run.max_average_cost_usd,
        max_p95_latency_ms=run.max_p95_latency_ms,
        spending_cap_usd=run.spending_cap_usd,
        estimated_cost_usd=run.estimated_cost_usd,
        actual_cost_usd=run.actual_cost_usd,
        current=current,
        new=new,
        warnings=warnings,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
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
