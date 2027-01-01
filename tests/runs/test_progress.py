import asyncio
import gc
import json
import uuid
from contextlib import suppress
from decimal import Decimal

import pytest
import uvicorn
from httpx import AsyncClient
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import delete, update
from sqlalchemy.exc import OperationalError

from api.redis import redis_db
from api.v1.models import Project, Result, Run, RunStatus
from api.v1.routes import run as run_routes
from api.v1.services import run_progress
from api.v1.services.run_progress import run_progress_service
from tests.factories import Workspace, create_workspace


@pytest.fixture(autouse=True)
def quick_updates(monkeypatch):
    monkeypatch.setattr(run_progress, "MIN_SECONDS_BETWEEN_UPDATES", 0.01)


@pytest.fixture
async def workspace(session) -> Workspace:
    """A run of one case, one version, and three repeats, with one answer."""
    created = await create_workspace(session)
    await session.commit()
    return created


async def _change_run(session, workspace, **values) -> None:
    await session.execute(
        update(Run).where(Run.id == workspace.run.id).values(**values)
    )
    await session.commit()


async def _add_result(session, workspace, *, repeat: int, **outcome) -> None:
    session.add(
        Result(
            project_id=workspace.project.id,
            run_id=workspace.run.id,
            run_version_id=workspace.run_version.id,
            dataset_version_id=workspace.dataset_version.id,
            test_case_id=workspace.case.id,
            repeat=repeat,
            **outcome,
        )
    )
    await session.commit()


async def _next(updates):
    return await asyncio.wait_for(anext(updates), 5)


async def test_progress_follows_a_run_to_its_end(session, workspace):
    run_id = workspace.run.id
    updates = run_progress_service.watch(run_id)

    first = await _next(updates)
    assert (first.completed, first.failed, first.total) == (1, 0, 3)
    assert not first.finished

    await _add_result(session, workspace, repeat=1, error="Timed out")
    await run_progress_service.announce(run_id)
    second = await _next(updates)
    assert (second.completed, second.failed) == (2, 1)

    await _change_run(
        session,
        workspace,
        status=RunStatus.COMPLETED,
        actual_cost_usd=Decimal("0.000012"),
    )
    await run_progress_service.announce(run_id)
    last = await _next(updates)
    assert last.finished
    assert last.actual_cost_usd == Decimal("0.000012")
    with pytest.raises(StopAsyncIteration):
        await _next(updates)


async def test_changes_arrive_without_an_announcement(session, workspace, monkeypatch):
    monkeypatch.setattr(run_progress, "REFRESH_SECONDS", 0.1)
    updates = run_progress_service.watch(workspace.run.id)
    await _next(updates)

    await _change_run(session, workspace, status=RunStatus.FAILED)

    assert (await _next(updates)).status == RunStatus.FAILED


async def test_progress_continues_while_redis_is_down(session, workspace, monkeypatch):
    dead = Redis(
        host="127.0.0.1",
        port=1,
        socket_connect_timeout=0.2,
        retry=Retry(NoBackoff(), 0),
    )
    monkeypatch.setattr(redis_db, "_client", dead)
    monkeypatch.setattr(redis_db, "_listener", dead)
    monkeypatch.setattr(run_progress, "REFRESH_SECONDS", 0.1)
    updates = run_progress_service.watch(workspace.run.id)
    assert (await asyncio.wait_for(anext(updates), 15)).completed == 1

    await _change_run(session, workspace, status=RunStatus.CANCELLED)
    await run_progress_service.announce(workspace.run.id)

    assert (await asyncio.wait_for(anext(updates), 15)).finished
    await dead.aclose()


async def test_too_many_viewers_do_not_block_redis(session, workspace, monkeypatch):
    listener = Redis.from_url(run_routes.config.REDIS_URL, max_connections=1)
    monkeypatch.setattr(redis_db, "_listener", listener)
    monkeypatch.setattr(run_progress, "REFRESH_SECONDS", 0.1)
    viewers = [run_progress_service.watch(workspace.run.id) for _ in range(3)]
    for viewer in viewers:
        await _next(viewer)

    assert await redis_db.client.ping()
    await _change_run(session, workspace, status=RunStatus.COMPLETED)
    for viewer in viewers:
        assert (await _next(viewer)).finished
        await viewer.aclose()
    await listener.aclose()


async def test_progress_survives_a_database_error(session, workspace, monkeypatch):
    monkeypatch.setattr(run_progress, "REFRESH_SECONDS", 0.1)
    updates = run_progress_service.watch(workspace.run.id)
    await _next(updates)
    get = run_progress_service.get
    failures = iter([ConnectionError(), OperationalError("", {}, Exception())])

    async def flaky_get(*args):
        for error in failures:
            raise error
        return await get(*args)

    monkeypatch.setattr(run_progress_service, "get", flaky_get)
    await _change_run(session, workspace, status=RunStatus.COMPLETED)

    assert (await _next(updates)).finished


async def test_a_client_that_stops_reading_releases_its_connection(
    app, session, workspace
):
    """Calls the app directly, to leave while an update is still being sent."""
    sending, left = asyncio.Event(), asyncio.Event()
    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            sending.set()
            await asyncio.Event().wait()

    path = f"/api/v1/runs/{workspace.run.id}/progress"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("testserver", 80),
    }
    # Garbage collection would hide a connection that was never released.
    gc.disable()
    try:
        request = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(sending.wait(), 10)
        # Each change is a new update, until the buffers are full and the route
        # is stuck handing one over.
        for cost in range(1, 9):
            await _change_run(session, workspace, actual_cost_usd=Decimal(cost))
            await run_progress_service.announce(workspace.run.id)
            await asyncio.sleep(0.1)
        assert await _listeners(workspace.run.id) == 1

        left.set()
        # FastAPI raises this when it's interrupted with its buffers full.
        with suppress(ExceptionGroup):
            await asyncio.wait_for(request, 10)
        del request

        async with asyncio.timeout(3):
            while await _listeners(workspace.run.id):
                await asyncio.sleep(0.05)
    finally:
        gc.enable()


async def test_watching_ends_when_the_run_is_deleted(session, workspace):
    updates = run_progress_service.watch(workspace.run.id)
    await _next(updates)

    await session.execute(delete(Project))
    await session.commit()
    await run_progress_service.announce(workspace.run.id)

    with pytest.raises(StopAsyncIteration):
        await _next(updates)


async def test_a_finished_run_is_sent_once(client, session, workspace):
    await _change_run(session, workspace, status=RunStatus.COMPLETED)

    response = await client.get(f"/api/v1/runs/{workspace.run.id}/progress")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    [line] = [line for line in response.text.splitlines() if line.startswith("data:")]
    assert json.loads(line.removeprefix("data:")) == {
        "status": "completed",
        "finished": True,
        "total": 3,
        "completed": 1,
        "failed": 0,
        "actualCostUsd": "0.000000000",
    }


async def test_an_unknown_run_is_404(client):
    response = await client.get(f"/api/v1/runs/{uuid.uuid4()}/progress")

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


async def test_progress_is_closed_unless_opened(client, workspace, monkeypatch):
    monkeypatch.setattr(run_routes.config, "ALLOW_UNCHECKED_ACCESS", False)

    response = await client.get(f"/api/v1/runs/{workspace.run.id}/progress")

    assert response.status_code == 404


@pytest.fixture
async def server_url(app):
    """The app on a real server: the in-memory client can't read a live stream."""
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, lifespan="off", timeout_graceful_shutdown=1
        )
    )
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await asyncio.wait_for(task, 10)


async def _listeners(run_id) -> int:
    channel = f"giusto:runs:{run_id}"
    [(_, count)] = await redis_db.client.pubsub_numsub(channel)
    return count


async def test_a_stream_is_live_and_ends_when_the_client_leaves(
    server_url, session, workspace
):
    url = f"{server_url}/api/v1/runs/{workspace.run.id}/progress"
    async with asyncio.timeout(20), AsyncClient() as http_client:
        async with http_client.stream("GET", url) as response:
            assert len(response.headers["X-Request-ID"]) == 36
            lines = response.aiter_lines()

            async def next_progress() -> dict:
                async for line in lines:
                    if line.startswith("data:"):
                        return json.loads(line.removeprefix("data:"))
                raise AssertionError("The stream ended")

            assert (await next_progress())["completed"] == 1
            await _add_result(session, workspace, repeat=1, answer="Hello")
            await run_progress_service.announce(workspace.run.id)
            assert (await next_progress())["completed"] == 2
            assert await _listeners(workspace.run.id) == 1

        while await _listeners(workspace.run.id):
            await asyncio.sleep(0.05)
