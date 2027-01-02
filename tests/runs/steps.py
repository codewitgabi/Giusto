"""What the tests of runs have in common."""

import uuid
from decimal import Decimal

from api.v1.models import (
    Dataset,
    DatasetVersion,
    Prompt,
    PromptVersion,
    TestCase,
)
from api.v1.services.model_price import model_price_service

CONNECTION = "openai"
MODEL = "test-model"


async def set_price(session, project, model, input=1, output=10) -> None:
    await model_price_service.save(
        session,
        project.id,
        CONNECTION,
        model,
        input_usd_per_million=Decimal(input),
        output_usd_per_million=Decimal(output),
    )


async def create_dataset(session, project, inputs) -> uuid.UUID:
    dataset = Dataset(project_id=project.id, name=uuid.uuid4().hex)
    session.add(dataset)
    await session.flush()
    version = DatasetVersion(project_id=project.id, dataset_id=dataset.id, number=1)
    session.add(version)
    await session.flush()
    session.add_all(
        TestCase(
            project_id=project.id,
            dataset_version_id=version.id,
            position=position,
            input=values,
        )
        for position, values in enumerate(inputs)
    )
    await session.commit()
    return version.id


async def create_prompt(session, project, *texts, **changes) -> uuid.UUID:
    prompt = Prompt(project_id=project.id, name=uuid.uuid4().hex)
    session.add(prompt)
    await session.flush()
    version = PromptVersion(
        **{
            "project_id": project.id,
            "prompt_id": prompt.id,
            "number": 1,
            "messages": [{"role": "user", "content": text} for text in texts],
            "provider": CONNECTION,
            "model": MODEL,
            "settings": {},
            **changes,
        }
    )
    session.add(version)
    await session.commit()
    return version.id


def runs_path(project, *parts) -> str:
    return "/".join([f"/api/v1/projects/{project.id}/runs", *map(str, parts)])


async def set_up_run(client, project, dataset_id, current_id, new_id, **changes):
    body = {
        "datasetVersionId": str(dataset_id),
        "currentVersionId": str(current_id),
        "newVersionId": str(new_id),
        **changes,
    }
    return await client.post(runs_path(project), json=body)
