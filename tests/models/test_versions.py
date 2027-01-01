"""Saved versions never change, so any past run can be repeated."""

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from api.database import db
from api.v1.models import (
    Dataset,
    DatasetVersion,
    PromptVersion,
    Run,
    ScorerVersion,
    TestCase,
)


@pytest.mark.parametrize(
    ("model", "change"),
    [
        (DatasetVersion, {"number": 2}),
        (TestCase, {"input": {"question": "Changed"}}),
        (PromptVersion, {"model": "other-model"}),
        (ScorerVersion, {"config": {"text": "thanks"}}),
    ],
)
async def test_a_saved_version_cannot_be_edited(session, workspace, model, change):
    with pytest.raises(IntegrityError, match="never change"):
        await session.execute(update(model).values(**change))


def _case(version: DatasetVersion, position: int) -> TestCase:
    return TestCase(
        project_id=version.project_id,
        dataset_version_id=version.id,
        position=position,
        input={},
    )


async def test_a_saved_dataset_version_takes_no_new_cases(session, workspace):
    session.add(_case(workspace.dataset_version, position=1))

    with pytest.raises(IntegrityError, match="takes no new cases"):
        await session.commit()


async def test_a_saved_dataset_version_keeps_its_cases(session, workspace):
    with pytest.raises(IntegrityError, match="keeps its cases"):
        await session.execute(delete(TestCase))


async def test_cases_can_be_added_in_batches_while_creating(session, workspace):
    version = DatasetVersion(
        project_id=workspace.project.id,
        dataset_id=workspace.dataset_version.dataset_id,
        number=2,
    )
    session.add(version)
    await session.flush()
    for position in range(2):
        async with session.begin_nested():
            session.add(_case(version, position))
    await session.commit()

    count = select(func.count()).where(TestCase.dataset_version_id == version.id)
    assert await session.scalar(count) == 2


async def test_a_dataset_used_by_a_run_cannot_be_deleted(session, workspace):
    with pytest.raises(IntegrityError, match="foreign key"):
        await session.execute(delete(Dataset))


async def test_an_unused_dataset_can_be_deleted(session, workspace):
    await session.execute(delete(Run))
    await session.execute(delete(Dataset))
    await session.commit()

    assert await session.scalar(select(func.count()).select_from(TestCase)) == 0


async def test_another_transaction_cannot_add_cases_to_an_unsaved_version(
    session, workspace
):
    version = DatasetVersion(
        project_id=workspace.project.id,
        dataset_id=workspace.dataset_version.dataset_id,
        number=2,
    )
    session.add(version)
    await session.flush()

    async with db.session() as other_session:
        other_session.add(_case(version, position=0))
        with pytest.raises(IntegrityError, match="takes no new cases"):
            await other_session.flush()


@pytest.mark.parametrize("missing", ["messages", "settings"])
async def test_a_prompt_version_needs_its_content(session, workspace, missing):
    content = {"messages": [], "settings": {}, missing: None}
    session.add(
        PromptVersion(
            project_id=workspace.project.id,
            prompt_id=workspace.prompt_version.prompt_id,
            number=2,
            provider="openai",
            model="test-model",
            **content,
        )
    )

    with pytest.raises(IntegrityError, match="null value"):
        await session.commit()


async def test_database_errors_do_not_contain_the_prompt(session, workspace):
    session.add(
        PromptVersion(
            project_id=workspace.project.id,
            prompt_id=workspace.prompt_version.prompt_id,
            number=1,
            messages=[{"role": "user", "content": "private customer text"}],
            provider="openai",
            model="test-model",
            settings={},
        )
    )

    with pytest.raises(IntegrityError) as error:
        await session.commit()
    assert "private customer text" not in str(error.value)
