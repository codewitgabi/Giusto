import asyncio
import time

import pytest
from sqlalchemy import delete, func, select

from api.v1.models import Project, Prompt, PromptVersion, Provider
from api.v1.services.connection import connection_service
from api.v1.services.prompt_template import MissingVariable, fill, find_variables
from tests.factories import create_project, create_workspace, sign_in_as


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in, with three connections."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    for name, provider, key, address in (
        ("openai", Provider.OPENAI, "sk-1", None),
        ("claude", Provider.ANTHROPIC, "sk-1", None),
        ("mine", Provider.CUSTOM, None, "https://models.example.com/v1"),
    ):
        await connection_service.save(
            session, created.id, name, provider, key=key, base_url=address
        )
    return created


def _path(project, *parts) -> str:
    return "/".join([f"/api/v1/projects/{project.id}/prompts", *map(str, parts)])


def _content(text="Answer {{question}}", **changes) -> dict:
    return {
        "messages": [{"role": "user", "content": text}],
        "connection": "openai",
        "model": "gpt-6-luna",
        **changes,
    }


async def _create(client, project, name="reply", **changes) -> str:
    body = {"name": name, **_content(**changes)}
    response = await client.post(_path(project), json=body)
    assert response.status_code == 201, response.text
    return response.json()["data"]["prompt"]["id"]


async def _save(client, project, prompt_id, base=1, **changes):
    return await client.post(
        _path(project, prompt_id, "versions"),
        json={"baseVersion": base, **_content(**changes)},
    )


async def test_a_prompt_is_saved_with_all_it_needs(client, project):
    messages = [
        {"role": "system", "content": "Be {{tone}}."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Yes?"},
        {"role": "user", "content": "{{ question }} {{tone}}"},
    ]
    settings = {"maxOutputTokens": 500, "temperature": 0, "reasoning": "none"}
    body = _content(messages=messages, settings=settings, model=" gpt-6-luna ")
    created = await client.post(_path(project), json={"name": " reply ", **body})

    assert created.status_code == 201
    data = created.json()["data"]
    assert data["prompt"]["name"] == "reply"
    version = data["version"]
    assert version["number"] == 1
    assert version["messages"] == messages
    assert (version["connection"], version["model"]) == ("openai", "gpt-6-luna")
    assert version["settings"] == {**settings, "topP": None}
    assert version["variables"] == ["tone", "question"]

    path = _path(project, data["prompt"]["id"], "versions", 1)
    assert (await client.get(path)).json()["data"] == version


async def test_a_change_makes_a_new_version(client, project):
    prompt_id = await _create(client, project)
    saved = await _save(client, project, prompt_id, text="New", model="gpt-6.1-sol")
    assert saved.status_code == 200
    assert saved.json()["data"]["isNew"] is True
    assert saved.json()["data"]["version"]["number"] == 2

    path = _path(project, prompt_id, "versions")
    versions = (await client.get(path)).json()["data"]
    assert [(v["number"], v["model"]) for v in versions] == [
        (2, "gpt-6.1-sol"),
        (1, "gpt-6-luna"),
    ]
    first = (await client.get(f"{path}/1")).json()["data"]
    assert first["messages"][0]["content"] == "Answer {{question}}"
    assert (await client.get(f"{path}/3")).status_code == 404
    assert (await client.get(f"{path}/99999999999")).status_code == 422

    await _create(client, project, name="a")
    listed = (await client.get(_path(project))).json()["data"]
    assert [(p["name"], p["lastVersion"]["number"]) for p in listed] == [
        ("a", 1),
        ("reply", 2),
    ]


async def test_saving_the_same_thing_twice_makes_one_version(client, project):
    settings = {"temperature": 1, "reasoning": "none"}
    prompt_id = await _create(client, project)
    for _ in range(2):
        # The second time, its base is outdated, as when a lost answer is retried.
        response = await _save(client, project, prompt_id, settings=settings)
        assert response.status_code == 200
        assert response.json()["data"]["version"]["number"] == 2
    assert response.json()["data"]["isNew"] is False

    # Only the last version counts, so an older one can come back.
    back = await _save(client, project, prompt_id, base=2)
    assert back.json()["data"]["version"]["number"] == 3


async def test_changes_to_an_older_version_are_refused(client, project):
    prompt_id = await _create(client, project)
    responses = await asyncio.gather(
        *[_save(client, project, prompt_id, text=f"New {n}") for n in range(4)]
    )
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409]
    refused = next(r for r in responses if r.status_code == 409).json()
    assert (refused["error"], refused["last_version"]) == ("version_outdated", 2)


@pytest.mark.parametrize(
    "model, settings, refused",
    [
        ("gpt-6.3-astra", {"temperature": 0.5}, "temperature"),
        ("gpt-6.3-astra", {"topP": 0.5, "reasoning": "low"}, "topP"),
        ("gpt-6.3-astra", {"reasoning": "none"}, "reasoning"),
        ("gpt-6-luna", {"temperature": 0.5}, "temperature"),
        ("gpt-6-luna", {"temperature": 0.5, "reasoning": "none"}, None),
        ("claude-opus-5-6", {"maxOutputTokens": 1_000_000}, "maxOutputTokens"),
        ("claude-haiku-4-5", {"temperature": 1.5}, "temperature"),
        ("claude-haiku-4-5", {"temperature": 1, "maxOutputTokens": 64_000}, None),
        # Only its provider knows what this one accepts.
        ("a-new-model", {"temperature": 0.5, "reasoning": "max"}, None),
    ],
)
async def test_settings_the_model_would_refuse_arent_saved(
    client, project, model, settings, refused
):
    connection = "claude" if model.startswith("claude") else "openai"
    changes = {"model": model, "settings": settings, "connection": connection}
    body = {"name": "new", **_content(**changes)}
    response = await client.post(_path(project), json=body)
    prompt_id = await _create(client, project)
    saved = await _save(client, project, prompt_id, **changes)
    if refused is None:
        assert (response.status_code, saved.status_code) == (201, 200)
        return
    for answer in (response, saved):
        assert answer.status_code == 422
        assert answer.json()["error"] == "unsupported_setting"
        assert answer.json()["setting"] == refused


async def test_a_custom_services_models_arent_judged_by_name(client, project):
    settings = {"temperature": 0.5}
    await _create(
        client, project, connection="mine", model="gpt-6.3-astra", settings=settings
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"messages": []},
        {"messages": [{"role": "assistant", "content": "x"}]},
        {
            "messages": [
                {"role": "user", "content": "x"},
                {"role": "system", "content": "x"},
                {"role": "user", "content": "x"},
            ]
        },
        {
            "messages": [
                {"role": "system", "content": "x"},
                {"role": "assistant", "content": "x"},
                {"role": "user", "content": "x"},
            ]
        },
        {"messages": [{"role": "user", "content": ""}]},
        {"messages": [{"role": "user", "content": "x", "name": "y"}]},
        {"text": "private {{question"},
        {"text": "private {{ }}"},
        {"text": "private {{{question}}"[:-1]},
        {"text": " \n"},
        {"text": " ".join(f"{{{{v{n}}}}}" for n in range(101))},
        {"model": " "},
        {"connection": "Not A Name"},
        {"settings": {"temperature": 2.1}},
        {"settings": {"temprature": 1}},
        {"settings": {"maxOutputTokens": 0}},
        {"settings": {"reasoning": "a lot"}},
        {"modle": "x"},
    ],
)
async def test_a_prompt_that_makes_no_sense_is_refused(
    client, project, changes, caplog
):
    body = {"name": "reply", **_content(**changes)}
    response = await client.post(_path(project), json=body)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_failed"
    assert "private" not in response.text + caplog.text


async def test_text_the_database_cant_hold_is_refused(client, project):
    for changes in ({"text": "a\0b"}, {"model": "a\0b"}):
        body = {"name": "reply", **_content(**changes)}
        response = await client.post(_path(project), json=body)
        assert response.status_code == 400


async def test_a_prompt_needs_a_connection_of_its_project(client, session, project):
    other = await create_project(session)
    await connection_service.save(
        session, other.id, "theirs", Provider.OPENAI, key="sk-1"
    )
    for name in ("missing", "theirs"):
        body = {"name": "reply", **_content(connection=name)}
        response = await client.post(_path(project), json=body)
        assert response.status_code == 404
        assert response.json()["error"] == "connection_not_found"


async def test_a_name_belongs_to_one_prompt_in_a_project(client, project):
    body = {"name": "reply", **_content()}
    responses = await asyncio.gather(
        *[client.post(_path(project), json=body) for _ in range(4)]
    )
    assert sorted(r.status_code for r in responses) == [201, 409, 409, 409]

    other = _path(project, await _create(client, project, name="other"))
    refused = await client.patch(other, json={"name": "reply"})
    assert (refused.status_code, refused.json()["error"]) == (409, "name_taken")
    renamed = await client.patch(other, json={"name": " new "})
    assert renamed.json()["data"]["name"] == "new"


async def test_a_prompt_can_be_deleted_until_a_run_uses_it(client, session, project):
    prompt_id = await _create(client, project)
    await _save(client, project, prompt_id, text="New")
    assert (await client.delete(_path(project, prompt_id))).status_code == 200
    assert (await client.delete(_path(project, prompt_id))).status_code == 404
    for table in (Prompt, PromptVersion):
        assert await session.scalar(select(func.count()).select_from(table)) == 0

    workspace = await create_workspace(session)
    await sign_in_as(client, session, workspace.project.owner_id)
    path = _path(workspace.project, workspace.prompt_version.prompt_id)
    refused = await client.delete(path)
    assert (refused.status_code, refused.json()["error"]) == (409, "prompt_in_use")


async def test_a_prompt_deleted_during_a_change_looks_missing(client, session, project):
    prompt_id = await _create(client, project)
    path = _path(project, prompt_id)
    # Deleted, but not yet for the others.
    await session.execute(delete(Prompt))
    changes = [
        asyncio.create_task(client.patch(path, json={"name": "new"})),
        asyncio.create_task(client.delete(path)),
        asyncio.create_task(_save(client, project, prompt_id, text="New")),
    ]
    await asyncio.sleep(0.5)
    assert not any(change.done() for change in changes)
    await session.commit()
    assert [r.status_code for r in await asyncio.gather(*changes)] == [404] * 3


async def test_another_projects_prompt_looks_missing(client, session, project):
    await _create(client, project)
    other = await create_workspace(session)
    await session.commit()
    theirs = other.prompt_version.prompt_id
    for response in (
        await client.get(_path(project, theirs, "versions")),
        await client.get(_path(project, theirs, "versions", 1)),
        await _save(client, project, theirs),
        await client.patch(_path(project, theirs), json={"name": "mine"}),
        await client.delete(_path(project, theirs)),
    ):
        assert response.status_code == 404
        assert response.json()["error"] == "not_found"
    listed = (await client.get(_path(project))).json()["data"]
    assert [prompt["name"] for prompt in listed] == ["reply"]


@pytest.mark.parametrize(
    "text, filled",
    [
        ("{{q}} and {{ q }}", "{{n}} and {{n}}"),
        ("{{n}} {{items}} {{none}}", '5 ["é", true] null'),
        ("{{a name (with, signs)}}", "x"),
        ('{"a": {"b": 1}} \\{{q}} {%q%}', '{"a": {"b": 1}} {{q}} {%q%}'),
        ("no variables }}", "no variables }}"),
        (r"C:\docs\\{{n}} \n", r"C:\docs\5 \n"),
        (r"\\\{{n}} \\\\{{n}} \\", r"\{{n}} \\5 \\"),
        (r"\textbf{{{n}}} {{{{n}}}}", r"\textbf{5} {{5}}"),
    ],
)
def test_filling_in_a_template(text, filled):
    values = {
        # Braces from a test case must stay as they are.
        "q": "{{n}}",
        "n": 5,
        "items": ["é", True],
        "none": None,
        "a name (with, signs)": "x",
    }
    find_variables([text])
    assert fill(text, values) == filled


def test_a_hostile_template_is_read_quickly():
    started = time.perf_counter()
    for text in ("\\" * 1_000_000, "\\" * 1_000_000 + "{{q}}", "{" * 1_000_000):
        try:
            find_variables([text])
        except ValueError:
            pass
    assert time.perf_counter() - started < 5


def test_a_missing_value_is_never_left_out_in_silence():
    with pytest.raises(MissingVariable) as caught:
        fill("{{q}} {{r}}", {"q": ""})
    assert caught.value.name == "r"
