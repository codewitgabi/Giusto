"""Builds rows for tests. Each function flushes what it adds; tests commit."""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.models import (
    Base,
    Dataset,
    DatasetVersion,
    HumanRating,
    Project,
    Prompt,
    PromptVersion,
    Result,
    Run,
    RunScorer,
    RunVersion,
    Score,
    Scorer,
    ScorerVersion,
    TestCase,
)


async def _add[Row: Base](session: AsyncSession, row: Row) -> Row:
    session.add(row)
    await session.flush()
    return row


@dataclass
class Workspace:
    """A project with one of everything, up to a finished and rated result."""

    project: Project
    dataset_version: DatasetVersion
    case: TestCase
    prompt_version: PromptVersion
    scorer: Scorer
    scorer_version: ScorerVersion
    run: Run
    run_version: RunVersion
    result: Result


async def create_workspace(session: AsyncSession) -> Workspace:
    project = await _add(session, Project(name="Support"))
    owned = {"project_id": project.id}

    dataset = await _add(session, Dataset(**owned, name="Replies"))
    dataset_version = await _add(
        session, DatasetVersion(**owned, dataset_id=dataset.id, number=1)
    )
    case = await _add(
        session,
        TestCase(
            **owned,
            dataset_version_id=dataset_version.id,
            position=0,
            input={"question": "Where is my order?"},
        ),
    )

    prompt = await _add(session, Prompt(**owned, name="Reply"))
    prompt_version = await _add(
        session,
        PromptVersion(
            **owned,
            prompt_id=prompt.id,
            number=1,
            messages=[{"role": "user", "content": "{{question}}"}],
            provider="openai",
            model="test-model",
            settings={"temperature": 0},
        ),
    )

    scorer = await _add(session, Scorer(**owned, name="Polite"))
    scorer_version = await _add(
        session,
        ScorerVersion(
            **owned,
            scorer_id=scorer.id,
            number=1,
            kind="contains",
            config={"text": "please"},
        ),
    )

    run = await _add(
        session,
        Run(
            **owned,
            dataset_version_id=dataset_version.id,
            tolerance=Decimal("0.05"),
        ),
    )
    run_version = await _add(
        session,
        RunVersion(
            **owned, run_id=run.id, position=0, prompt_version_id=prompt_version.id
        ),
    )
    await _add(
        session,
        RunScorer(
            **owned,
            run_id=run.id,
            scorer_version_id=scorer_version.id,
            is_primary=True,
        ),
    )

    result = await _add(
        session,
        Result(
            **owned,
            run_id=run.id,
            run_version_id=run_version.id,
            dataset_version_id=dataset_version.id,
            test_case_id=case.id,
            repeat=0,
            answer="On its way.",
        ),
    )
    await _add(
        session,
        Score(
            **owned, result_id=result.id, scorer_version_id=scorer_version.id, value=0
        ),
    )
    await _add(
        session,
        HumanRating(**owned, result_id=result.id, scorer_id=scorer.id, value=1),
    )
    return Workspace(
        project=project,
        dataset_version=dataset_version,
        case=case,
        prompt_version=prompt_version,
        scorer=scorer,
        scorer_version=scorer_version,
        run=run,
        run_version=run_version,
        result=result,
    )
