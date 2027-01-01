import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Depends
from fastapi.sse import EventSourceResponse

from api.database import AppSession, get_db
from api.v1.dependencies import ProjectAccess, current_project, project_access
from api.v1.models import Project, Run
from api.v1.schemas.run import RunProgress
from api.v1.services.run_progress import run_progress_service
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/projects/{project_id}/runs", tags=["Runs"])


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
