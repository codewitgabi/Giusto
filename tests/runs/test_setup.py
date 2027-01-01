import time
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update

from api.v1.models import (
    Connection,
    Dataset,
    DatasetVersion,
    Project,
    Prompt,
    PromptVersion,
    Provider,
    Result,
    Run,
    RunStatus,
    RunVersion,
    TestCase,
)
from api.v1.services.connection import connection_service
from api.v1.services.model_price import model_price_service
from api.v1.services.prompt_template import fill
from api.v1.services.run_estimate import PromptMeasure
from tests.factories import create_project, create_workspace, sign_in_as

CONNECTION = "openai"
MODEL = "test-model"


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in, with a model that has a price."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    await connection_service.save(
        session, created.id, CONNECTION, Provider.OPENAI, key="sk-1"
    )
    await _set_price(session, created, MODEL)
    return created


async def _set_price(session, project, model, input=1, output=10) -> None:
    await model_price_service.save(
        session,
        project.id,
        CONNECTION,
        model,
        input_usd_per_million=Decimal(input),
        output_usd_per_million=Decimal(output),
    )


async def _dataset(session, project, inputs) -> uuid.UUID:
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


async def _prompt(session, project, *texts, **changes) -> uuid.UUID:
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


def _path(project, *parts) -> str:
    return "/".join([f"/api/v1/projects/{project.id}/runs", *map(str, parts)])


async def _set_up(client, project, dataset_id, current_id, new_id, **changes):
    body = {
        "datasetVersionId": str(dataset_id),
        "currentVersionId": str(current_id),
        "newVersionId": str(new_id),
        **changes,
    }
    return await client.post(_path(project), json=body)


async def _simple(client, session, project, **changes):
    """Set up a run that compares a prompt with itself on one case."""
    dataset_id = await _dataset(session, project, [{"q": "Hi"}])
    prompt_id = await _prompt(session, project, "{{q}}")
    return await _set_up(client, project, dataset_id, prompt_id, prompt_id, **changes)


async def test_a_run_is_set_up_with_its_expected_cost(client, session, project):
    dataset_id = await _dataset(session, project, [{"q": "x" * 40}, {"q": "x" * 80}])
    current = await _prompt(session, project, "{{q}}")
    new = await _prompt(
        session, project, "{{q}}{{q}}", settings={"max_output_tokens": 2000}
    )
    response = await _set_up(client, project, dataset_id, current, new)

    assert response.status_code == 201, response.text
    run = response.json()["data"]
    assert (run["status"], run["caseCount"], run["repeats"]) == ("pending", 2, 3)
    assert run["parallelCalls"] == 20
    # Three times 10 and 20 tokens, each with 4 for the message.
    assert run["current"]["estimatedInputTokens"] == 3 * (14 + 24)
    assert run["current"]["estimatedOutputTokens"] == 6000
    assert run["current"]["outputBasis"] == "guess"
    assert run["current"]["estimatedCostUsd"] == "0.060114000"
    assert run["current"]["highestCostUsd"] is None
    assert run["new"]["estimatedInputTokens"] == 3 * (24 + 44)
    assert run["new"]["estimatedCostUsd"] == "0.060204000"
    assert run["new"]["highestCostUsd"] == "0.120204000"
    assert run["estimatedCostUsd"] == "0.120318000"
    assert run["spendingCapUsd"] == "0.250000000"
    assert run["actualCostUsd"] == "0.000000000"
    assert run["warnings"] == ["too_few_cases"]

    assert (await client.get(_path(project, run["id"]))).json()["data"] == run
    saved = (await session.scalars(select(RunVersion))).all()
    assert {(side.provider, side.base_url) for side in saved} == {("openai", None)}


async def test_past_answers_say_how_long_the_next_will_be(client, session, project):
    first = (await _simple(client, session, project)).json()["data"]
    side = (await session.scalars(select(RunVersion))).first()
    case_id = await session.scalar(select(TestCase.id))
    for repeat, tokens in enumerate((100, 300, None)):
        session.add(
            Result(
                project_id=project.id,
                run_id=side.run_id,
                run_version_id=side.id,
                dataset_version_id=uuid.UUID(first["datasetVersionId"]),
                test_case_id=case_id,
                repeat=repeat,
                output_tokens=tokens,
                **({"answer": "Hi"} if tokens else {"error": "timed_out"}),
            )
        )
    await session.commit()
    second = await _set_up(
        client,
        project,
        first["datasetVersionId"],
        first["current"]["promptVersionId"],
        first["new"]["promptVersionId"],
        repeats=1,
    )
    current = second.json()["data"]["current"]
    assert current["outputBasis"] == "past_answers"
    assert current["estimatedOutputTokens"] == 200

    # The connection now leads to another service, whose answers can be longer.
    await connection_service.remove(session, project.id, CONNECTION)
    await connection_service.save(
        session,
        project.id,
        "service",
        Provider.CUSTOM,
        key=None,
        base_url="https://models.example.com/v1",
    )
    await session.execute(
        update(Connection).where(Connection.name == "service").values(name=CONNECTION)
    )
    await session.commit()
    await _set_price(session, project, MODEL)
    third = await _set_up(
        client,
        project,
        first["datasetVersionId"],
        first["current"]["promptVersionId"],
        first["new"]["promptVersionId"],
    )
    assert third.json()["data"]["current"]["outputBasis"] == "guess"


async def test_every_problem_is_listed_at_once(client, session, project):
    inputs = [{"q": "x"}, {"other": "x"}, {"q": " ", "other": "x"}]
    dataset_id = await _dataset(session, project, inputs)
    current = await _prompt(
        session, project, "{{q}}", "{{q}} {{private}}", model="no-price"
    )
    new = await _prompt(session, project, "{{q}}", provider="removed")
    response = await _set_up(client, project, dataset_id, current, new)

    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid_run"
    problems = [
        (e["field"], e["type"], e.get("variable"), e.get("first_positions"))
        for e in body["errors"]
    ]
    assert problems == [
        ("currentVersionId", "missing_input", "q", [1]),
        ("currentVersionId", "missing_input", "private", [0, 1, 2]),
        ("currentVersionId", "price_missing", None, None),
        ("newVersionId", "missing_input", "q", [1]),
        ("newVersionId", "blank_message", None, [2]),
        ("newVersionId", "connection_not_found", None, None),
    ]
    assert await session.scalar(select(func.count()).select_from(Run)) == 0


async def test_a_setting_the_model_no_longer_takes_is_found(client, session, project):
    settings = {"temperature": 0.5}
    prompt_id = await _prompt(
        session, project, "Hi", model="gpt-6.3-astra", settings=settings
    )
    dataset_id = await _dataset(session, project, [{"q": "x"}])
    response = await _set_up(client, project, dataset_id, prompt_id, prompt_id)
    assert {e["type"] for e in response.json()["errors"]} == {"unsupported_setting"}


async def test_a_prompt_that_would_fill_the_memory_is_refused(client, session, project):
    dataset_id = await _dataset(session, project, [{"q": "x" * 200_000}])
    prompt_id = await _prompt(session, project, "{{q}}" * 100_000)
    started = time.perf_counter()
    response = await _set_up(client, project, dataset_id, prompt_id, prompt_id)
    assert {e["type"] for e in response.json()["errors"]} == {"prompt_too_long"}
    assert time.perf_counter() - started < 10


async def test_a_free_model_still_gets_a_cap(client, session, project):
    await _set_price(session, project, MODEL, 0, 0)
    run = (await _simple(client, session, project)).json()["data"]
    assert run["estimatedCostUsd"] == "0.000000000"
    assert run["spendingCapUsd"] == "0.010000000"


async def test_limits_are_kept(client, session, project):
    limits = {
        "repeats": 1,
        "parallelCalls": 5,
        "maxAverageCostUsd": "0.01",
        "maxP95LatencyMs": 2000,
        "spendingCapUsd": "0.001",
    }
    run = (await _simple(client, session, project, **limits)).json()["data"]
    assert (run["repeats"], run["parallelCalls"]) == (1, 5)
    assert Decimal(run["maxAverageCostUsd"]) == Decimal("0.01")
    assert run["maxP95LatencyMs"] == 2000
    assert run["warnings"] == ["too_few_cases", "cap_below_expected_cost"]


@pytest.mark.parametrize(
    "change",
    [
        {"repeats": 2},
        {"repeats": 11},
        {"parallelCalls": 0},
        {"parallelCalls": 51},
        {"spendingCapUsd": "0"},
        {"maxAverageCostUsd": "-1"},
        {"maxP95LatencyMs": 0},
        {"spendingCap": "1"},
    ],
)
async def test_a_limit_that_makes_no_sense_is_refused(client, project, change):
    nothing = uuid.uuid4()
    response = await _set_up(client, project, nothing, nothing, nothing, **change)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_failed"


async def test_a_run_uses_only_its_own_projects_data(client, session, project):
    other = await create_workspace(session)
    await session.commit()
    dataset_id = await _dataset(session, project, [{"question": "x"}])
    prompt_id = await _prompt(session, project, "{{question}}")
    theirs = other.prompt_version.id
    for ids, error in (
        ((other.dataset_version.id, prompt_id, prompt_id), "dataset_version_not_found"),
        ((dataset_id, theirs, prompt_id), "prompt_version_not_found"),
        ((dataset_id, prompt_id, theirs), "prompt_version_not_found"),
    ):
        response = await _set_up(client, project, *ids)
        assert (response.status_code, response.json()["error"]) == (404, error)

    for method in ("GET", "DELETE"):
        response = await client.request(method, _path(project, other.run.id))
        assert response.status_code == 404
    page = (await client.get(_path(project))).json()["data"]
    assert page == {"runs": [], "nextBefore": None}


async def test_runs_are_listed_a_page_at_a_time(client, session, project):
    made = [
        (await _simple(client, session, project)).json()["data"]["id"] for _ in range(3)
    ]
    first = (await client.get(_path(project), params={"limit": 2})).json()["data"]
    assert [run["id"] for run in first["runs"]] == [made[2], made[1]]
    # Someone deletes the last run on the page before the next one is asked for.
    assert (await client.delete(_path(project, made[1]))).status_code == 200
    params = {"limit": 2, "before": first["nextBefore"]}
    last = (await client.get(_path(project), params=params)).json()["data"]
    assert [run["id"] for run in last["runs"]] == [made[0]]
    assert last["nextBefore"] is None
    wrong = await client.get(_path(project), params={"before": made[0]})
    assert wrong.status_code == 422


async def test_the_highest_cost_allowed_can_be_saved(client, session, project):
    await _set_price(session, project, MODEL, 1_000_000, 1_000_000)
    dataset_id = await _dataset(session, project, [{"n": n} for n in range(10_000)])
    settings = {"max_output_tokens": 10_000_000}
    prompt_id = await _prompt(session, project, "{{n}}", settings=settings)
    response = await _set_up(
        client, project, dataset_id, prompt_id, prompt_id, repeats=9
    )
    assert response.status_code == 201, response.text
    highest = Decimal(response.json()["data"]["new"]["highestCostUsd"])
    assert highest > 900_000_000_000


async def test_a_run_can_be_deleted_unless_its_running(client, session, project):
    run_id = (await _simple(client, session, project)).json()["data"]["id"]
    run = await session.get(Run, uuid.UUID(run_id))
    run.status = RunStatus.RUNNING
    await session.commit()
    refused = await client.delete(_path(project, run_id))
    assert (refused.status_code, refused.json()["error"]) == (409, "run_is_running")

    run.status = RunStatus.COMPLETED
    await session.commit()
    assert (await client.delete(_path(project, run_id))).status_code == 200
    assert (await client.get(_path(project, run_id))).status_code == 404
    assert await session.scalar(select(func.count()).select_from(RunVersion)) == 0


async def test_a_full_dataset_is_measured_quickly(client, session, project):
    inputs = [{"q": "x" * (n % 3000), "n": n} for n in range(10_000)]
    dataset_id = await _dataset(session, project, inputs)
    prompt_id = await _prompt(session, project, "{{q}} {{n}}")
    other_id = await _prompt(session, project, "{{n}} {{q}}")
    started = time.perf_counter()
    response = await _set_up(client, project, dataset_id, prompt_id, other_id)
    assert response.status_code == 201
    assert response.json()["data"]["warnings"] == []
    assert time.perf_counter() - started < 10


def test_measuring_agrees_with_filling_in():
    texts = [r"Say \{{x}} {{a}} é {{b}}{{b}}", "{{{a}}} 日本"]
    for values in ({"a": "{{b}}", "b": ["é", 1]}, {"a": "", "b": None}):
        measure = PromptMeasure([{"content": text} for text in texts])
        measure.add(0, values)
        filled = "".join(fill(text, values) for text in texts)
        weight = sum(1 if character.isascii() else 4 for character in filled)
        # Rounded up, with 4 tokens for each message.
        assert list(measure.input_tokens) == [8 + -(-weight // 4)]
