"""What the tests that carry out runs have in common."""

import asyncio
import json
from decimal import Decimal

import httpx2
from sqlalchemy import select

from api.v1.models import Job, Result
from api.v1.services.jobs import job_service
from tests.providers.replies import openai_reply
from tests.runs.steps import (
    CONNECTION,
    create_dataset,
    create_prompt,
    runs_path,
    set_up_run,
)

# What an answer of ``openai_reply()`` costs: 100 tokens at $1 and 50 at $10 a million.
ANSWER_COST = Decimal("0.0006")


class Model:
    """Stands in for the provider, and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.most_at_once = 0
        self._at_once = 0
        # Tests replace this. It gets the prompt, and how often it was asked before.
        self.reply = lambda prompt, before: openai_reply()

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            # Saving a connection checks its key.
            return httpx2.Response(200, json={"data": []})
        prompt = json.loads(request.content)["input"][0]["content"]
        if not isinstance(prompt, str):
            prompt = prompt[0]["text"]
        before = self.asked.count(prompt)
        self.asked.append(prompt)
        self._at_once += 1
        self.most_at_once = max(self.most_at_once, self._at_once)
        try:
            await asyncio.sleep(0.01)
            reply = self.reply(prompt, before)
            if asyncio.iscoroutine(reply):
                reply = await reply
        finally:
            self._at_once -= 1
        if isinstance(reply, httpx2.Response):
            return reply
        return httpx2.Response(200, json=reply)


def fail(status: int, code: str | None = None, **headers: str) -> httpx2.Response:
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    body = {"error": {"message": "No", "code": code}}
    return httpx2.Response(status, json=body, headers=names)


async def set_up(
    client,
    session,
    project,
    *,
    cases=2,
    new="new {{q}}",
    same=False,
    current_connection=CONNECTION,
    **changes,
) -> dict:
    """Set up a run, which can compare a prompt with itself."""
    dataset_id = await create_dataset(
        session, project, [{"q": str(n)} for n in range(cases)]
    )
    current = await create_prompt(
        session, project, "current {{q}}", provider=current_connection
    )
    response = await set_up_run(
        client,
        project,
        dataset_id,
        current,
        current if same else await create_prompt(session, project, new),
        **changes,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def start(client, project, run, cost=None):
    return await client.post(
        runs_path(project, run["id"], "start"),
        json={"confirmedCostUsd": cost or run["estimatedCostUsd"]},
    )


async def carry_out(client, session, project, run) -> dict:
    """Start a run, do its job as a worker would, and return the run."""
    started = await start(client, project, run)
    assert started.status_code == 200, started.text
    assert started.json()["data"]["status"] == "running"
    return await do_job(client, session, project, run)


async def do_job(client, session, project, run) -> dict:
    job = await session.scalar(select(Job))
    await session.commit()
    async with asyncio.timeout(30):
        await job_service.run(job)
    return (await client.get(runs_path(project, run["id"]))).json()["data"]


async def results(session) -> list[Result]:
    fresh = {"populate_existing": True}
    found = list(await session.scalars(select(Result), execution_options=fresh))
    await session.commit()
    return found
