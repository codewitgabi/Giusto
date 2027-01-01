import asyncio
from decimal import Decimal

import pytest

from api.v1.models import Project, Provider
from api.v1.services.connection import connection_service
from api.v1.services.model_price import model_price_service
from api.v1.services.providers import Tokens
from tests.factories import create_project, sign_in_as

ROUTER = "https://openrouter.ai/api/v1"
LOCAL = "http://localhost:11434/v1"
MILLION = Tokens(input=1_000_000, output=1_000_000)


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in, with a connection to OpenAI."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    await connection_service.save(
        session, created.id, "openai", Provider.OPENAI, key="sk-1"
    )
    return created


async def _connect(session, project, base_url: str, name: str = "mine") -> None:
    await connection_service.save(
        session, project.id, name, Provider.CUSTOM, key=None, base_url=base_url
    )


def _path(project, name: str = "model-prices") -> str:
    return f"/api/v1/projects/{project.id}/{name}"


def _price(model: str = "llama4", connection: str = "mine", **changes) -> dict:
    return {
        "connection": connection,
        "model": model,
        "inputUsdPerMillion": "0.25",
        "outputUsdPerMillion": 2,
        **changes,
    }


async def _find(session, project, connection: str, model: str):
    return await model_price_service.find(session, project.id, connection, model)


async def test_a_project_can_price_a_model_of_its_own(client, session, project):
    await _connect(session, project, LOCAL)
    assert await _find(session, project, "mine", "llama4") is None

    saved = await client.put(_path(project), json=_price(" llama4 "))
    assert saved.status_code == 200
    first = saved.json()["data"]
    assert first["model"] == "llama4"
    assert Decimal(first["inputUsdPerMillion"]) == Decimal("0.25")
    price = await _find(session, project, "mine", "llama4")
    assert price.cost(MILLION) == Decimal("2.25")

    free = _price(inputUsdPerMillion=0, outputUsdPerMillion=0)
    replaced = (await client.put(_path(project), json=free)).json()["data"]
    assert replaced["id"] == first["id"]
    # Free is a price, which isn't the same as having none.
    price = await _find(session, project, "mine", "llama4")
    assert price.cost(MILLION) == 0
    assert (await client.get(_path(project))).json()["data"] == [replaced]

    path = f"{_path(project)}/{first['id']}"
    assert (await client.delete(path)).status_code == 200
    assert (await client.delete(path)).status_code == 404
    assert await _find(session, project, "mine", "llama4") is None


async def test_a_projects_own_price_comes_before_the_known_one(
    client, session, project
):
    known = await _find(session, project, "openai", "gpt-6-luna")
    assert known.input_usd_per_million > 0
    await client.put(_path(project), json=_price("gpt-6-luna", "openai"))
    own = await _find(session, project, "openai", "gpt-6-luna")
    assert own.cost(MILLION) == Decimal("2.25")


async def test_a_custom_service_is_known_by_its_address(session, project):
    await _connect(session, project, ROUTER, "router")
    await _connect(session, project, LOCAL, "local")
    known = await _find(session, project, "router", "openai/gpt-5")
    assert known.cost(MILLION) > 0
    # The same name on another service may cost anything.
    assert await _find(session, project, "local", "openai/gpt-5") is None


async def test_a_price_is_never_guessed(session, project):
    await _connect(session, project, ROUTER)
    for connection, model in (
        ("openai", "gpt-99"),
        ("openai", "text-embedding-3-small"),
        ("no-such-connection", "gpt-6-luna"),
        # The price list has this one, but without a price.
        ("mine", "deepseek/deepseek-r1:free"),
    ):
        assert await _find(session, project, connection, model) is None, model


async def test_a_new_address_drops_the_old_prices(client, session, project):
    await _connect(session, project, LOCAL)
    free = _price(inputUsdPerMillion=0, outputUsdPerMillion=0)
    await client.put(_path(project), json=free)
    await client.put(_path(project), json=_price("gpt-99", "openai"))

    await _connect(session, project, LOCAL)
    assert await _find(session, project, "mine", "llama4") is not None
    await _connect(session, project, "https://paid.example/v1")
    assert await _find(session, project, "mine", "llama4") is None
    # Only that connection's.
    assert await _find(session, project, "openai", "gpt-99") is not None


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "  "},
        {"model": "m" * 201},
        {"inputUsdPerMillion": -1},
        {"inputUsdPerMillion": "NaN"},
        {"inputUsdPerMillion": None},
        {"outputUsdPerMillion": 1_000_001},
        {"outputUsdPerMillion": "0.0000001"},
    ],
)
async def test_a_price_that_makes_no_sense_is_refused(client, project, changes):
    body = {**_price(connection="openai"), **changes}
    assert (await client.put(_path(project), json=body)).status_code == 422


async def test_prices_stay_in_their_project(client, session, project):
    other = await create_project(session)
    await _connect(session, other, LOCAL, "theirs")
    theirs = await model_price_service.save(
        session,
        other.id,
        "theirs",
        "llama4",
        input_usd_per_million=Decimal(1),
        output_usd_per_million=Decimal(1),
    )

    refused = await client.put(_path(project), json=_price(connection="theirs"))
    assert refused.status_code == 404
    assert refused.json()["error"] == "connection_not_found"
    assert (await client.delete(f"{_path(project)}/{theirs.id}")).status_code == 404
    assert (await client.get(_path(project))).json()["data"] == []
    assert await _find(session, project, "theirs", "llama4") is None
    models = (await client.get(_path(project, "models"))).json()["data"]
    assert {model["connection"] for model in models} == {"openai"}
    assert await _find(session, other, "theirs", "llama4") is not None


async def test_models_are_listed_for_each_connection(client, session, project):
    for name in (Provider.GEMINI, Provider.ANTHROPIC):
        await connection_service.save(session, project.id, name, name, key="k")
    await _connect(session, project, ROUTER, "router")
    await _connect(session, project, LOCAL)
    await client.put(_path(project), json=_price())
    await client.put(_path(project), json=_price("gpt-6-luna", "openai"))

    response = await client.get(_path(project, "models"))
    assert response.status_code == 200
    models = {(m["connection"], m["model"]): m for m in response.json()["data"]}
    assert {connection for connection, _ in models} == {
        "openai",
        "gemini",
        "anthropic",
        "router",
        "mine",
    }

    luna = models["openai", "gpt-6-luna"]
    assert luna["isOwnPrice"] is True
    assert Decimal(luna["outputUsdPerMillion"]) == 2
    assert luna["settings"]["samplingNeedsNoReasoning"] is True
    opus = models["anthropic", "claude-opus-5-6"]
    assert opus["isOwnPrice"] is False
    assert opus["settings"]["temperature"] is False
    assert "none" not in opus["settings"]["reasoning"]
    llama = models["mine", "llama4"]
    assert (llama["name"], llama["settings"]) == (None, None)
    assert models["router", "openai/gpt-5"]["settings"] is None
    assert not [name for _, name in models if "image" in name or "banana" in name]


async def test_two_saves_at_once_leave_one_price(client, project):
    saves = [client.put(_path(project), json=_price("m", "openai")) for _ in range(4)]
    assert {r.status_code for r in await asyncio.gather(*saves)} == {200}
    assert len((await client.get(_path(project))).json()["data"]) == 1
