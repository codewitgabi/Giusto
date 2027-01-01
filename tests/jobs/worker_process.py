"""A worker with one test handler, run as its own process so it can be killed."""

import asyncio
import uuid

from sqlalchemy.dialects.postgresql import insert

import worker
from api.database import db
from api.v1.models import Job, Result
from api.v1.services.jobs import job_service


@job_service.handler("test.answer")
async def save_answer(job: Job) -> None:
    """
    Save a result slowly enough for the test to interrupt it either side. The
    times differ so that jobs don't all finish together, leaving none running.
    """
    await asyncio.sleep(0.2 + 0.15 * (job.payload["repeat"] % 4))
    async with db.session() as session:
        await session.execute(
            insert(Result)
            .values(
                id=uuid.uuid4(),
                project_id=job.project_id,
                answer="Hello",
                **job.payload,
            )
            .on_conflict_do_nothing()
        )
        await session.commit()
    await asyncio.sleep(0.3)


if __name__ == "__main__":
    asyncio.run(worker.main())
