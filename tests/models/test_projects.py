"""Projects stay apart, and deleting one leaves nothing behind."""

from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from api.v1.models import Base, Job, Project, Provider, Run, RunVersion, Score
from api.v1.services.api_key import api_key_service
from api.v1.services.connection import connection_service
from api.v1.services.model_price import model_price_service
from tests.factories import NO_ESTIMATE, create_workspace

SHARED_TABLES = {"projects", "users", "user_sessions", "auth_attempts"}
OWNED_TABLES = [
    table for table in Base.metadata.sorted_tables if table.name not in SHARED_TABLES
]


@pytest.mark.parametrize("table", OWNED_TABLES, ids=lambda table: table.name)
def test_every_table_belongs_to_a_project(table):
    assert not table.c.project_id.nullable
    for constraint in table.foreign_key_constraints:
        # Links inside a run or a dataset version are already limited to its project.
        assert {"project_id", "run_id", "dataset_version_id"} & set(
            constraint.column_keys
        ), constraint.name


async def test_a_run_cannot_use_another_projects_data(session, workspace):
    other = await create_workspace(session)
    await session.commit()

    for row in (
        Run(
            project_id=workspace.project.id,
            dataset_version_id=other.dataset_version.id,
            spending_cap_usd=Decimal(1),
            estimated_cost_usd=Decimal(0),
        ),
        RunVersion(
            project_id=workspace.project.id,
            run_id=workspace.run.id,
            position=1,
            prompt_version_id=other.prompt_version.id,
            **NO_ESTIMATE,
        ),
        Score(
            project_id=workspace.project.id,
            result_id=workspace.result.id,
            scorer_version_id=other.scorer_version.id,
            value=1,
        ),
    ):
        with pytest.raises(IntegrityError, match="foreign key"):
            async with session.begin_nested():
                session.add(row)


async def test_deleting_a_project_deletes_only_its_rows(session, workspace):
    other = await create_workspace(session)
    for project in (workspace.project, other.project):
        session.add(Job(project_id=project.id, kind="test.nothing", payload={}))
        await api_key_service.create(session, project.id, "CI")
        await connection_service.save(
            session, project.id, "openai", Provider.OPENAI, key="sk-1"
        )
        await model_price_service.save(
            session,
            project.id,
            "openai",
            "gpt-99",
            input_usd_per_million=Decimal(1),
            output_usd_per_million=Decimal(1),
        )
    await session.commit()

    await session.execute(delete(Project).where(Project.id == workspace.project.id))
    await session.commit()

    for table in OWNED_TABLES:
        owners = set(await session.scalars(select(table.c.project_id)))
        assert owners == {other.project.id}, table.name
    assert await session.scalar(select(func.count()).select_from(Project)) == 1
