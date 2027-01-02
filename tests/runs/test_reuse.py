import asyncio
from collections import Counter
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, update

from api.v1.models import (
    Connection,
    Job,
    Project,
    PromptVersion,
    Provider,
    Result,
    Run,
)
from api.v1.models.base import utc_now
from api.v1.services import saved_answers
from api.v1.services.connection import connection_service
from api.v1.services.jobs import job_service
from api.v1.services.saved_answers import CallKeys
from tests.providers.replies import openai_reply
from tests.runs.execution import (
    ANSWER_COST,
    carry_out,
    do_job,
    fail,
    results,
    set_up,
    start,
)
from tests.runs.steps import (
    CONNECTION,
    MODEL,
    create_dataset,
    create_prompt,
    runs_path,
    set_price,
    set_up_run,
)


async def _finish(client, session, project, run) -> dict:
    await session.execute(delete(Job))
    await session.commit()
    done = await carry_out(client, session, project, run)
    assert done["status"] == "completed"
    return done


async def _run(client, session, project, **options) -> dict:
    run = await set_up(client, session, project, **options)
    return await _finish(client, session, project, run)


async def _results_of(session, run) -> list[Result]:
    return [result for result in await results(session) if str(result.run_id) == run]


async def test_changing_only_the_new_prompt_buys_only_its_answers(
    client, session, project, model
):
    await _run(client, session, project)
    model.asked.clear()

    run = await set_up(client, session, project, new="newer {{q}}")
    assert run["reuseAnswers"] is True
    current, new = run["current"], run["new"]
    assert (current["estimatedReusedAnswers"], new["estimatedReusedAnswers"]) == (6, 0)
    assert Decimal(current["estimatedCostUsd"]) == 0
    assert run["estimatedCostUsd"] == new["estimatedCostUsd"]

    done = await _finish(client, session, project, run)
    assert Counter(model.asked) == {"newer 0": 3, "newer 1": 3}
    assert Decimal(done["actualCostUsd"]) == 6 * ANSWER_COST

    path = runs_path(project, run["id"], "answers")
    case = (await client.get(path)).json()["data"]["cases"][0]
    assert [answer["reused"] for answer in case["current"]] == [True] * 3
    assert [answer["reused"] for answer in case["new"]] == [False] * 3
    for answer in case["current"]:
        assert (answer["answer"], answer["model"]) == ("hi", "exact-version")
        assert (answer["stopReason"], answer["inputTokens"]) == ("finished", 100)
        # What it cost when it was bought.
        assert Decimal(answer["costUsd"]) == ANSWER_COST
        assert answer["latencyMs"] is not None


async def test_an_answer_is_used_once_in_a_run(client, session, project, model):
    """So a prompt that's compared with itself still gets different answers."""
    await _run(client, session, project, cases=1)
    model.asked.clear()
    # Six calls are the same, and three of their answers are saved.
    run = await set_up(client, session, project, cases=1, same=True)
    reused = [run[side]["estimatedReusedAnswers"] for side in ("current", "new")]
    assert sum(reused) == 3
    await _finish(client, session, project, run)
    assert model.asked == ["current 0"] * 3
    sources = [
        result.reused_from_id
        for result in await _results_of(session, run["id"])
        if result.reused
    ]
    assert len(set(sources)) == len(sources) == 3

    # Six are bought by now. The copies don't count as more.
    model.asked.clear()
    run = await set_up(client, session, project, cases=1, same=True, repeats=5)
    await _finish(client, session, project, run)
    assert len(model.asked) == 4


async def test_cases_with_the_same_input_get_different_answers(
    client, session, project, model
):
    await _run(client, session, project, cases=1, repeats=1)
    model.asked.clear()
    run = await set_up(client, session, project, new="current {{q}}", repeats=1)
    await _finish(client, session, project, run)
    # Both versions ask the same, but only one answer is saved.
    assert Counter(model.asked) == {"current 0": 1, "current 1": 2}


async def test_reusing_can_be_switched_off(client, session, project, model):
    await _run(client, session, project)
    model.asked.clear()
    run = await set_up(client, session, project, reuseAnswers=False)
    assert run["reuseAnswers"] is False
    assert run["current"]["estimatedReusedAnswers"] == 0
    await _finish(client, session, project, run)
    assert len(model.asked) == 12
    assert not any(result.reused for result in await results(session))


@pytest.mark.parametrize(
    "change",
    [
        update(Result).values(created_at=func.now() - timedelta(days=8)),
        update(Result).values(answer=None, error="unavailable"),
    ],
    ids=["too_old", "failed"],
)
async def test_other_answers_are_not_reused(client, session, project, model, change):
    await _run(client, session, project)
    await session.execute(change)
    await session.commit()
    run = await set_up(client, session, project)
    assert run["current"]["estimatedReusedAnswers"] == 0
    model.asked.clear()
    await _finish(client, session, project, run)
    assert len(model.asked) == 12


async def test_answers_from_another_place_are_not_reused(
    client, session, project, model
):
    await _run(client, session, project)
    await session.execute(
        update(Connection).values(
            provider=Provider.CUSTOM,
            base_url="https://models.example.com/v1",
            encrypted_key=None,
        )
    )
    await session.commit()
    run = await set_up(client, session, project)
    assert run["current"]["estimatedReusedAnswers"] == 0


def _key(*, base_url=None, text="{{a}} {{b}}", settings=None, **inputs):
    prompt = PromptVersion(
        messages=[{"role": "user", "content": text}],
        model="m",
        settings=settings or {},
    )
    provider = Provider.CUSTOM if base_url else Provider.OPENAI
    return CallKeys(provider, base_url, prompt).find(inputs)


def test_only_the_same_call_has_the_same_key():
    key = _key(a="1", b="x")
    # An input that the prompt doesn't use isn't sent, and 1 is sent as "1".
    assert key == _key(b="x", a=1, c="more") and key is not None
    others = [
        _key(a="1x", b=""),
        _key(a="x", b="1"),
        _key(a="1", b="x", text="{{b}} {{a}}"),
        _key(a="1", b="x", settings={"temperature": 0}),
        _key(a="1", b="x", base_url="https://one.example.com"),
        _key(a="1", b="x", base_url="https://two.example.com"),
        _key(a="\ud800", b="x"),
    ]
    assert len({key, *others}) == 8
    assert _key(a="1") is None


async def test_another_model_or_setting_is_another_call(
    client, session, project, model
):
    await _run(client, session, project)
    await set_price(session, project, "other-model")
    for changes in ({"model": "other-model"}, {"settings": {"max_output_tokens": 9}}):
        run = await set_up(client, session, project, current_changes=changes)
        assert run["current"]["estimatedReusedAnswers"] == 0


async def test_another_projects_answers_are_not_reused(client, session, project, model):
    """Even if both have the same owner."""
    await _run(client, session, project)
    other = Project(owner_id=project.owner_id, name="Other")
    session.add(other)
    await session.commit()
    await connection_service.save(
        session, other.id, CONNECTION, Provider.OPENAI, key="sk-2"
    )
    await set_price(session, other, MODEL)
    model.asked.clear()
    run = await set_up(client, session, other)
    assert run["current"]["estimatedReusedAnswers"] == 0
    await _finish(client, session, other, run)
    assert len(model.asked) == 12


async def test_a_run_can_reuse_every_answer(client, session, project, model):
    first = await _run(client, session, project, cases=3)
    model.asked.clear()
    run = await set_up(client, session, project, cases=3)
    assert Decimal(run["estimatedCostUsd"]) == 0
    done = await _finish(client, session, project, run)
    assert model.asked == []
    assert Decimal(done["actualCostUsd"]) == 0
    assert len(await _results_of(session, run["id"])) == 18

    # They stay, and stay marked, without the run that bought them.
    assert (await client.delete(runs_path(project, first["id"]))).status_code == 200
    saved = await results(session)
    assert len(saved) == 18
    assert all(result.reused and result.answer == "hi" for result in saved)


async def test_answers_that_became_too_old_change_the_cost(
    client, session, project, model
):
    await _run(client, session, project)
    run = await set_up(client, session, project)
    await session.execute(
        update(Result).values(created_at=func.now() - timedelta(days=8))
    )
    await session.commit()
    refused = await start(client, project, run)
    assert (refused.status_code, refused.json()["error"]) == (409, "estimate_changed")
    shown = (await client.get(runs_path(project, run["id"]))).json()["data"]
    assert shown["current"]["estimatedReusedAnswers"] == 0
    assert Decimal(shown["estimatedCostUsd"]) > 0


async def test_answers_that_disappear_after_the_start_are_bought(
    client, session, project, model
):
    """Nothing was expected to be bought, so the cap is the smallest one."""
    await _run(client, session, project)
    run = await set_up(client, session, project)
    await session.execute(delete(Job))
    await session.commit()
    await start(client, project, run)
    await session.execute(delete(Result))
    await session.commit()
    done = await do_job(client, session, project, run)
    assert Decimal(done["spendingCapUsd"]) == Decimal("0.01")
    assert Decimal(done["actualCostUsd"]) <= Decimal("0.01")


@pytest.mark.parametrize(
    "price, length, settings, is_bought",
    [
        # Each call is expected to cost 3 cents, and the cap is one.
        ({"input": 3, "output": Decimal("0.01")}, 40_000, {}, False),
        # It's expected to cost far less than a cent, unlike one of 1,000 tokens.
        ({"input": 1, "output": 75}, 1, {"max_output_tokens": 10}, True),
    ],
)
async def test_the_cap_holds_if_answers_to_reuse_disappear(
    client, session, project, model, price, length, settings, is_bought
):
    await set_price(session, project, MODEL, **price)
    options = {
        "inputs": [{"q": "x" * length}],
        "same": True,
        "repeats": 1,
        "current_changes": {"settings": settings},
    }
    for _ in range(2):
        run = await set_up(client, session, project, reuseAnswers=False, **options)
        await _finish(client, session, project, run)
    run = await set_up(client, session, project, **options)
    assert Decimal(run["estimatedCostUsd"]) == 0
    await session.execute(delete(Job))
    await session.commit()
    await start(client, project, run)
    await session.execute(delete(Result))
    await session.commit()
    model.asked.clear()
    done = await do_job(client, session, project, run)
    assert Decimal(done["spendingCapUsd"]) == Decimal("0.01")
    assert bool(model.asked) is is_bought


async def test_answers_dont_become_too_old_during_a_run(
    client, session, project, model, monkeypatch
):
    await _run(client, session, project)
    almost = timedelta(days=6, hours=23)
    await session.execute(update(Result).values(created_at=func.now() - almost))
    await session.execute(delete(Job))
    await session.commit()
    run = await set_up(client, session, project)
    await start(client, project, run)
    later = utc_now() + timedelta(hours=2)
    monkeypatch.setattr(saved_answers, "utc_now", lambda: later)
    model.asked.clear()
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert model.asked == []


async def test_the_estimate_shares_answers_out_as_the_run_does(
    client, session, project, model
):
    dataset_id = await create_dataset(session, project, [{"q": "0"}])
    prompt_id = await create_prompt(session, project, "current {{q}}")
    other_id = await create_prompt(session, project, "new {{q}}")
    ids = (dataset_id, prompt_id)
    first = (await set_up_run(client, project, *ids, other_id)).json()["data"]
    await _finish(client, session, project, first)

    # Six calls are the same, and three of their answers are saved.
    run = (await set_up_run(client, project, *ids, prompt_id)).json()["data"]
    reused = [run[side]["estimatedReusedAnswers"] for side in ("current", "new")]
    assert reused == [2, 1]
    done = await _finish(client, session, project, run)
    assert Decimal(done["spendingCapUsd"]) == Decimal("0.01")
    counts = Counter(
        result.run_version_id
        for result in await _results_of(session, run["id"])
        if result.reused
    )
    assert sorted(counts.values()) == [1, 2]


async def test_a_resumed_run_doesnt_reuse_an_answer_twice(
    client, session, project, model
):
    await _run(client, session, project, repeats=5, cases=1)
    model.reply = lambda prompt, before: fail(401, "invalid_api_key")
    run = await set_up(client, session, project, repeats=9, cases=1)
    await session.execute(delete(Job))
    await session.commit()
    done = await carry_out(client, session, project, run)
    assert done["stopReason"] == "key_refused"
    assert len(await _results_of(session, run["id"])) == 10

    model.reply = lambda prompt, before: openai_reply()
    model.asked.clear()
    await session.execute(delete(Job))
    await session.commit()
    path = runs_path(project, run["id"])
    rest = (await client.get(f"{path}/remaining")).json()["data"]
    assert (rest["answers"], rest["reusedAnswers"]) == (8, 0)
    resumed = await client.post(f"{path}/resume", json={"confirmedCostUsd": "1"})
    assert resumed.status_code == 200, resumed.text
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert len(model.asked) == 8


async def test_a_resumed_run_can_reuse_answers_from_since_then(
    client, session, project, model
):
    """The cap doesn't matter if nothing has to be bought."""
    run = await set_up(client, session, project)
    await start(client, project, run)
    path = runs_path(project, run["id"])
    assert (await client.post(f"{path}/cancel")).status_code == 200
    await _run(client, session, project)
    await session.execute(
        update(Run).values(spending_cap_usd=Decimal("0.001"), has_default_cap=False)
    )
    await session.execute(update(Run).values(actual_cost_usd=Decimal("0.002")))
    await session.execute(delete(Job))
    await session.commit()
    model.asked.clear()
    rest = (await client.get(f"{path}/remaining")).json()["data"]
    assert (rest["answers"], rest["reusedAnswers"]) == (12, 12)
    assert Decimal(rest["estimatedCostUsd"]) == 0
    resumed = await client.post(f"{path}/resume", json={"confirmedCostUsd": "0"})
    assert resumed.status_code == 200, resumed.text
    done = await do_job(client, session, project, run)
    assert done["status"] == "completed"
    assert model.asked == []


async def test_two_workers_cant_reuse_an_answer_twice(client, session, project, model):
    await _run(client, session, project, cases=5)
    run = await set_up(client, session, project, cases=5)
    await session.execute(delete(Job))
    await session.commit()
    await start(client, project, run)
    job = await session.scalar(select(Job))
    await session.commit()
    model.asked.clear()
    async with asyncio.timeout(20):
        await asyncio.gather(job_service.run(job), job_service.run(job))
    assert model.asked == []
    assert len(await _results_of(session, run["id"])) == 30
