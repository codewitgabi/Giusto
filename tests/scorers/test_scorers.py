import asyncio

import pytest
from sqlalchemy import func, select

from api.v1.models import Project, Scorer, ScorerVersion
from tests.factories import create_project, create_workspace, sign_in_as

CONTAINS = {"kind": "contains", "text": "sorry", "ignoreCase": False}


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    return created


def _path(project, *parts) -> str:
    return "/".join([f"/api/v1/projects/{project.id}/scorers", *map(str, parts)])


async def _create(client, project, name="polite", config=CONTAINS) -> str:
    response = await client.post(_path(project), json={"name": name, "config": config})
    assert response.status_code == 201, response.text
    return response.json()["data"]["scorer"]["id"]


async def _save(client, project, scorer_id, config, base=1):
    return await client.post(
        _path(project, scorer_id, "versions"),
        json={"baseVersion": base, "config": config},
    )


async def _try(client, project, config, answer, **options):
    response = await client.post(
        _path(project, "try"), json={"config": config, "answer": answer, **options}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.parametrize(
    "config",
    [
        {"kind": "exact", "text": None, "ignoreCase": True},
        CONTAINS,
        # The text \u0000 in a pattern is fine, unlike the character.
        {"kind": "regex", "pattern": r"^\d+\u0000$", "ignoreCase": False},
        {
            "kind": "json_schema",
            "schema": {"type": "object", "properties": {"some_name": {"const": 1.5}}},
            "allowCodeBlock": True,
        },
    ],
)
async def test_each_kind_is_saved_as_it_was_sent(client, project, config):
    scorer_id = await _create(client, project, config=config)
    response = await client.get(_path(project, scorer_id, "versions", 1))
    assert response.json()["data"]["config"] == config


async def test_a_schema_is_saved_only_if_it_can_be_returned(client, project):
    def nested(levels: int) -> dict:
        value = {}
        for _ in range(levels - 2):
            value = {"a": value}
        return {"kind": "json_schema", "schema": {"const": value}}

    scorer_id = await _create(client, project, config=nested(64))
    found = await client.get(_path(project, scorer_id, "versions", 1))
    assert found.status_code == 200
    refused = await client.post(
        _path(project), json={"name": "deeper", "config": nested(66)}
    )
    assert (refused.status_code, refused.json()["error"]) == (422, "invalid_scorer")


async def test_an_edit_is_a_new_version(client, project):
    scorer_id = await _create(client, project)
    same = (await _save(client, project, scorer_id, CONTAINS)).json()["data"]
    assert (same["isNew"], same["version"]["number"]) == (False, 1)

    exact = {"kind": "exact", "text": "sorry"}
    saved = (await _save(client, project, scorer_id, exact)).json()["data"]
    assert (saved["isNew"], saved["version"]["number"]) == (True, 2)
    first = await client.get(_path(project, scorer_id, "versions", 1))
    assert first.json()["data"]["config"] == CONTAINS

    outdated = await _save(client, project, scorer_id, {**exact, "text": "no"})
    assert outdated.status_code == 409
    assert outdated.json()["error"] == "version_outdated"
    assert outdated.json()["last_version"] == 2

    listed = (await client.get(_path(project, scorer_id, "versions"))).json()["data"]
    assert [(v["number"], v["kind"]) for v in listed] == [(2, "exact"), (1, "contains")]
    scorers = (await client.get(_path(project))).json()["data"]
    assert [(s["name"], s["lastVersion"]["number"]) for s in scorers] == [("polite", 2)]


async def test_one_and_true_are_different_schemas(client, project):
    """Python says that they're equal."""
    scorer_id = await _create(
        client, project, config={"kind": "json_schema", "schema": {"const": 1}}
    )
    changed = {"kind": "json_schema", "schema": {"const": True}}
    saved = (await _save(client, project, scorer_id, changed)).json()["data"]
    assert saved["isNew"]


async def test_two_saves_at_once_make_one_next_version(client, project):
    scorer_id = await _create(client, project)
    responses = await asyncio.gather(
        *(
            _save(client, project, scorer_id, {"kind": "exact", "text": text})
            for text in ("a", "b")
        )
    )
    assert sorted(response.status_code for response in responses) == [200, 409]


@pytest.mark.parametrize(
    "config",
    [
        {"kind": "regex", "pattern": "("},
        {"kind": "json_schema", "schema": {"type": "nope"}},
        {"kind": "json_schema", "schema": {"const": "a" * 50_000}},
        {"kind": "exact", "text": "a\0"},
    ],
)
async def test_a_scorer_that_could_never_work_is_refused(
    client, session, project, config
):
    for path, body in (
        (_path(project), {"name": "broken", "config": config}),
        (_path(project, "try"), {"config": config, "answer": "a"}),
    ):
        response = await client.post(path, json=body)
        assert response.status_code == 422
        assert response.json()["error"] == "invalid_scorer"
    assert await session.scalar(select(func.count()).select_from(Scorer)) == 0


@pytest.mark.parametrize("schema", ['{"const": NaN}', r'{"const": "\ud800"}'])
async def test_a_schema_that_cant_be_saved_is_refused(client, project, schema):
    response = await client.post(
        _path(project),
        content='{"name": "a", "config": {"kind": "json_schema", "schema": %s}}'
        % schema,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "config",
    [
        {"kind": "other"},
        {"kind": "contains", "text": " "},
        {"kind": "contains", "text": "a", "ignorecase": True},
        {"kind": "regex"},
        {"kind": "regex", "pattern": "a" * 2001},
    ],
)
async def test_a_config_with_mistakes_is_refused(client, project, config):
    response = await client.post(_path(project), json={"name": "a", "config": config})
    assert response.status_code == 422


async def test_an_example_is_scored_without_saving(client, session, project):
    passed = await _try(client, project, CONTAINS, "We're sorry.")
    assert passed == {
        "value": 1,
        "reason": "The answer contains the text",
        "error": None,
    }
    exact = {"kind": "exact"}
    assert (await _try(client, project, exact, "[1]", expected=[1]))["value"] == 1
    missing = await _try(client, project, exact, "a")
    assert missing == {"value": None, "reason": None, "error": "expected_missing"}
    assert await session.scalar(select(func.count()).select_from(Scorer)) == 0


async def test_rename_and_delete(client, session, project):
    scorer_id = await _create(client, project)
    await _create(client, project, name="other")
    taken = await client.patch(_path(project, scorer_id), json={"name": "other"})
    assert (taken.status_code, taken.json()["error"]) == (409, "name_taken")
    again = await client.post(
        _path(project), json={"name": "other", "config": CONTAINS}
    )
    assert (again.status_code, again.json()["error"]) == (409, "name_taken")
    renamed = await client.patch(_path(project, scorer_id), json={"name": " kind "})
    assert renamed.json()["data"]["name"] == "kind"

    assert (await client.delete(_path(project, scorer_id))).status_code == 200
    assert await session.scalar(select(func.count()).select_from(ScorerVersion)) == 1


async def test_a_scorer_that_a_run_used_stays(client, session):
    workspace = await create_workspace(session)
    await sign_in_as(client, session, workspace.project.owner_id)
    path = _path(workspace.project, workspace.scorer.id)
    refused = await client.delete(path)
    assert (refused.status_code, refused.json()["error"]) == (409, "scorer_in_use")
    assert (await client.get(f"{path}/versions/1")).status_code == 200


async def test_another_projects_scorer_looks_missing(client, session, project):
    """Even if both have the same owner."""
    other = Project(owner_id=project.owner_id, name="Other")
    session.add(other)
    await session.commit()
    scorer_id = await _create(client, project)
    responses = [
        await client.get(_path(other, scorer_id, "versions")),
        await client.get(_path(other, scorer_id, "versions", 1)),
        await _save(client, other, scorer_id, CONTAINS),
        await client.patch(_path(other, scorer_id), json={"name": "a"}),
        await client.delete(_path(other, scorer_id)),
    ]
    assert {response.status_code for response in responses} == {404}
    assert (await client.get(_path(other))).json()["data"] == []
