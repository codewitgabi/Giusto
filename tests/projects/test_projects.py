import pytest

from tests.factories import create_project, create_user, sign_in_as


@pytest.fixture
async def user(client, session):
    """The signed-in user."""
    created = await create_user(session)
    await sign_in_as(client, session, created.id)
    return created


async def test_a_project_can_be_created_found_and_renamed(client, user):
    created = await client.post("/api/v1/projects", json={"name": "  Support bot "})
    assert created.status_code == 201
    project = created.json()["data"]
    assert set(project) == {"id", "name", "createdAt", "updatedAt"}
    assert project["name"] == "Support bot"

    path = f"/api/v1/projects/{project['id']}"
    renamed = await client.patch(path, json={"name": "Help desk"})

    assert renamed.status_code == 200
    found = (await client.get(path)).json()["data"]
    assert found == renamed.json()["data"]
    assert found["name"] == "Help desk"
    assert found["updatedAt"] > project["updatedAt"]


async def test_the_list_has_only_your_projects_newest_first(client, session, user):
    await create_project(session)
    await session.commit()
    for name in ("First", "Second"):
        await client.post("/api/v1/projects", json={"name": name})

    response = await client.get("/api/v1/projects")

    assert [project["name"] for project in response.json()["data"]] == [
        "Second",
        "First",
    ]


@pytest.mark.parametrize("name", ["", "   ", "x" * 201, None])
async def test_a_project_needs_a_name(client, user, name):
    response = await client.post("/api/v1/projects", json={"name": name})

    assert response.status_code == 422
    assert [error["field"] for error in response.json()["errors"]] == ["name"]
