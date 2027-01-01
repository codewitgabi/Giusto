import pytest
from sqlalchemy.exc import IntegrityError

from api.v1.models import (
    DatasetVersion,
    HumanRating,
    Result,
    RunScorer,
    RunVersion,
    ScorerVersion,
    TestCase,
)
from tests.factories import NO_ESTIMATE


def _result(workspace, **changes) -> Result:
    return Result(
        **{
            "project_id": workspace.project.id,
            "run_id": workspace.run.id,
            "run_version_id": workspace.run_version.id,
            "dataset_version_id": workspace.dataset_version.id,
            "test_case_id": workspace.case.id,
            "repeat": 1,
            "answer": "Hello",
            **changes,
        }
    )


async def test_an_answer_is_saved_once_per_version_case_and_repeat(session, workspace):
    session.add(_result(workspace))
    await session.commit()

    session.add(_result(workspace))
    with pytest.raises(IntegrityError, match="uq_results"):
        await session.commit()


@pytest.mark.parametrize("changes", [{"error": "Timed out"}, {"answer": None}])
async def test_a_result_is_either_an_answer_or_an_error(session, workspace, changes):
    session.add(_result(workspace, **changes))

    with pytest.raises(IntegrityError, match="either_answer_or_error"):
        await session.commit()


async def test_an_empty_answer_is_still_an_answer(session, workspace):
    session.add(_result(workspace, answer=""))
    await session.commit()


async def test_a_run_can_compare_a_version_with_itself(session, workspace):
    session.add(
        RunVersion(
            project_id=workspace.project.id,
            run_id=workspace.run.id,
            position=1,
            prompt_version_id=workspace.prompt_version.id,
            **NO_ESTIMATE,
        )
    )
    await session.commit()


async def test_a_run_has_one_primary_scorer(session, workspace):
    second = ScorerVersion(
        project_id=workspace.project.id,
        scorer_id=workspace.scorer.id,
        number=2,
        kind="exact",
        config={},
    )
    session.add(second)
    await session.flush()
    session.add(
        RunScorer(
            project_id=workspace.project.id,
            run_id=workspace.run.id,
            scorer_version_id=second.id,
            is_primary=True,
        )
    )

    with pytest.raises(IntegrityError, match="uq_run_scorers_primary"):
        await session.commit()


async def test_a_run_takes_only_its_own_dataset_versions_cases(session, workspace):
    newer = DatasetVersion(
        project_id=workspace.project.id,
        dataset_id=workspace.dataset_version.dataset_id,
        number=2,
    )
    session.add(newer)
    await session.flush()
    case = TestCase(
        project_id=workspace.project.id,
        dataset_version_id=newer.id,
        position=0,
        input={},
    )
    session.add(case)
    await session.commit()

    for dataset_version in (workspace.dataset_version, newer):
        with pytest.raises(IntegrityError, match="foreign key"):
            async with session.begin_nested():
                session.add(
                    _result(
                        workspace,
                        test_case_id=case.id,
                        dataset_version_id=dataset_version.id,
                    )
                )


async def test_a_result_is_rated_once_per_scorer(session, workspace):
    session.add(
        HumanRating(
            project_id=workspace.project.id,
            result_id=workspace.result.id,
            scorer_id=workspace.scorer.id,
            value=0,
        )
    )

    with pytest.raises(IntegrityError, match="uq_human_ratings"):
        await session.commit()
