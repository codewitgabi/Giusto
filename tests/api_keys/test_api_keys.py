import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from api.v1.dependencies import project_access
from api.v1.models import ApiKey, Project
from api.v1.models.base import utc_now
from api.v1.services.api_key import api_key_service
from api.v1.utils.exceptions import APIError
from tests.factories import create_project, sign_in_as


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    return created


def _path(project, suffix: str = "/api-keys") -> str:
    return f"/api/v1/projects/{project.id}{suffix}"


async def _use(client, project, key: str):
    headers = {"Authorization": f"Bearer {key}"}
    return await client.get(_path(project, ""), headers=headers)


async def test_a_key_is_shown_once_and_works_until_revoked(client, project):
    response = await client.post(_path(project), json={"name": "  CI "})
    assert response.status_code == 201
    created = response.json()["data"]
    key = created.pop("key")
    assert key.startswith(created["prefix"])
    assert created["prefix"].startswith("giusto_")
    assert created["name"] == "CI"

    listed = await client.get(_path(project))
    assert listed.json()["data"] == [created]
    assert key not in listed.text

    client.cookies.clear()
    assert (await _use(client, project, key)).status_code == 200


async def test_a_revoked_key_stops_at_once(client, session, project):
    api_key, key = await api_key_service.create(session, project.id, "CI")
    assert (await _use(client, project, key)).status_code == 200

    revoked = await client.delete(_path(project, f"/api-keys/{api_key.id}"))

    assert revoked.status_code == 200
    # The owner's cookie is still sent, but must not stand in for a bad key.
    response = await _use(client, project, key)
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_api_key"


@pytest.mark.parametrize("header", ["{key}", "Bearer ", "Basic {key}", ""])
async def test_a_malformed_header_is_refused(client, session, project, header):
    """The owner's cookie is sent too, and must not hide the mistake."""
    _, key = await api_key_service.create(session, project.id, "CI")

    response = await client.get(
        _path(project, ""), headers={"Authorization": header.format(key=key)}
    )

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_api_key"
    assert "Bearer" in response.json()["message"]


async def test_a_stream_loses_access_when_its_key_is_revoked(session, project):
    api_key, key = await api_key_service.create(session, project.id, "CI")
    find_project = await project_access(project.id, None, key)
    assert (await find_project(session)).id == project.id

    await api_key_service.revoke(session, project.id, api_key.id)

    with pytest.raises(APIError):
        await find_project(session)


async def test_only_the_projects_own_keys_can_be_listed_or_revoked(
    client, session, project
):
    other = await create_project(session)
    api_key, _ = await api_key_service.create(session, other.id, "CI")

    assert (await client.get(_path(project))).json()["data"] == []
    for missing in (api_key.id, uuid.uuid4()):
        response = await client.delete(_path(project, f"/api-keys/{missing}"))
        assert response.status_code == 404
    assert await session.scalar(select(func.count()).select_from(ApiKey)) == 1


async def test_the_key_is_neither_stored_nor_logged(client, session, project, caplog):
    response = await client.post(_path(project), json={"name": "CI"})
    key = response.json()["data"]["key"]
    await _use(client, project, key)
    await _use(client, project, key + "x")

    row = (await session.execute(select(ApiKey.__table__))).one()
    assert key not in str(row)
    assert key not in str([record.__dict__ for record in caplog.records])


async def test_last_use_is_saved_at_most_once_a_minute(client, session, project):
    _, key = await api_key_service.create(session, project.id, "CI")

    async def last_used():
        [listed] = (await client.get(_path(project))).json()["data"]
        return listed["lastUsedAt"]

    assert await last_used() is None
    await _use(client, project, key)
    first = await last_used()
    assert first is not None
    await _use(client, project, key)
    assert await last_used() == first

    await session.execute(
        update(ApiKey).values(last_used_at=utc_now() - timedelta(minutes=2))
    )
    await session.commit()
    await _use(client, project, key)
    assert await last_used() >= first


@pytest.mark.parametrize("name", ["", "   ", "x" * 101])
async def test_a_key_needs_a_name(client, project, name):
    response = await client.post(_path(project), json={"name": name})

    assert response.status_code == 422
