"""Builds rows for tests. Each function flushes what it adds; tests commit."""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from api.v1.dependencies import SESSION_COOKIE
from api.v1.models import (
    Base,
    Dataset,
    DatasetVersion,
    HumanRating,
    OutputBasis,
    Project,
    Prompt,
    PromptVersion,
    Provider,
    Result,
    Run,
    RunScorer,
    RunVersion,
    Score,
    Scorer,
    ScorerVersion,
    TestCase,
    User,
    UserSession,
)
from api.v1.models.base import utc_now
from api.v1.utils.security import hash_token, new_token

# What a run version needs, for tests that don't look at it.
NO_ESTIMATE = {
    "provider": Provider.OPENAI,
    "estimated_input_tokens": 0,
    "estimated_output_tokens": 0,
    "output_basis": OutputBasis.GUESS,
    "estimated_cost_usd": Decimal(0),
}


async def _add[Row: Base](session: AsyncSession, row: Row) -> Row:
    session.add(row)
    await session.flush()
    return row


async def create_user(session: AsyncSession) -> User:
    """Add a user who can't sign in with a password. Use ``sign_in_as``."""
    email = f"{uuid.uuid4().hex}@example.com"
    return await _add(session, User(email=email, password_hash="unusable"))


async def sign_in_as(
    client: AsyncClient, session: AsyncSession, user_id: uuid.UUID
) -> None:
    """Give a client a user's session, without the slow password check."""
    token = new_token()
    session.add(
        UserSession(
            user_id=user_id,
            token_hash=hash_token(token),
            expires_at=utc_now() + timedelta(hours=1),
        )
    )
    await session.commit()
    client.cookies.set(SESSION_COOKIE, token)


async def create_project(session: AsyncSession) -> Project:
    """Add a project with an owner of its own."""
    owner = await create_user(session)
    return await _add(session, Project(owner_id=owner.id, name="Support"))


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
    project = await create_project(session)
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
            spending_cap_usd=Decimal(1),
            estimated_cost_usd=Decimal(0),
        ),
    )
    run_version = await _add(
        session,
        RunVersion(
            **owned,
            run_id=run.id,
            position=0,
            prompt_version_id=prompt_version.id,
            **NO_ESTIMATE,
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
