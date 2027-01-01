import asyncio
import os
import subprocess
import sys

from sqlalchemy import func, select

from api.v1.models import Job, JobStatus, Result
from api.v1.services.jobs import job_service
from tests.conftest import ROOT_DIR
from tests.factories import create_workspace

JOBS = 12


def _start_worker(log) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "tests.jobs.worker_process"],
        cwd=ROOT_DIR,
        env={**os.environ, "JOB_LEASE_SECONDS": "2", "WORKER_CONCURRENCY": "4"},
        stdout=log,
        stderr=subprocess.STDOUT,
    )


async def test_killing_a_worker_loses_and_repeats_nothing(session, tmp_path):
    workspace = await create_workspace(session)
    for repeat in range(1, JOBS + 1):
        job_service.enqueue(
            session,
            project_id=workspace.project.id,
            kind="test.answer",
            payload={
                "run_id": str(workspace.run.id),
                "run_version_id": str(workspace.run_version.id),
                "dataset_version_id": str(workspace.dataset_version.id),
                "test_case_id": str(workspace.case.id),
                "repeat": repeat,
            },
        )
    await session.commit()

    async def count(model, *conditions) -> int:
        found = await session.scalar(
            select(func.count()).select_from(model).where(*conditions)
        )
        await session.commit()
        return found

    running = Job.status == JobStatus.RUNNING
    saved_answers = Result.repeat > 0
    log_path = tmp_path / "workers.log"
    with log_path.open("wb") as log:
        workers = [_start_worker(log)]
        try:
            async with asyncio.timeout(40):
                # Kill it once it has finished some jobs and is running others.
                while await count(Job) == JOBS or not await count(Job, running):
                    await asyncio.sleep(0.02)
                workers[0].kill()
                workers[0].wait()
                assert await count(Job, running), "the kill should interrupt a job"

                workers.append(_start_worker(log))
                while await count(Job):
                    await asyncio.sleep(0.1)
        except TimeoutError:
            raise AssertionError(log_path.read_text()) from None
        finally:
            for process in workers:
                process.kill()
                process.wait()

    assert await count(Result, saved_answers) == JOBS
