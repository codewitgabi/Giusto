import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Depends
from fastapi.sse import EventSourceResponse

from api.database import db
from api.v1.schemas.run import RunProgress
from api.v1.services.run_progress import run_progress_service
from api.v1.utils.config import config
from api.v1.utils.exceptions import APIError

router = APIRouter(prefix="/runs", tags=["Runs"])


async def find_run(run_id: uuid.UUID) -> uuid.UUID:
    """
    Check that the run exists while an error can still be sent: once a stream
    has started, its status code can't change.
    """
    # Nothing checks yet whether the caller may see the run's project.
    if not config.ALLOW_UNCHECKED_ACCESS:
        raise APIError(404, "not_found")
    async with db.session() as session:
        if await run_progress_service.get(session, run_id) is None:
            raise APIError(404, "not_found")
    return run_id


async def follow_run(
    run_id: uuid.UUID = Depends(find_run),
) -> AsyncIterator[AsyncGenerator[RunProgress]]:
    """
    Provide a run's updates, and close them after the response. FastAPI doesn't
    close the route's own generator if the client leaves at the wrong moment.
    """
    async with aclosing(run_progress_service.watch(run_id)) as updates:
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
