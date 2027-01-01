import asyncio
import base64
import os
import sys

import pytest
from pydantic import SecretStr
from sqlalchemy import select, update

from api.v1.models import Project, Provider, ProviderKey
from api.v1.services.provider_key import provider_key_service
from api.v1.utils.config import Config, config
from api.v1.utils.encryption import DecryptionError
from tests.conftest import ROOT_DIR
from tests.factories import create_project, sign_in_as

KEY = "sk-test-51f0c2a9"
OLD, NEW = (base64.b64encode(bytes([n]) * 32).decode() for n in (0, 1))


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    return created


def _path(project, provider: str = "") -> str:
    return f"/api/v1/projects/{project.id}/provider-keys{provider and '/' + provider}"


def _use_encryption_keys(monkeypatch, *keys: str) -> None:
    monkeypatch.setattr(config, "ENCRYPTION_KEYS", SecretStr(",".join(keys)))


async def test_a_key_can_be_saved_replaced_and_removed(client, session, project):
    saved = await client.put(_path(project, "openai"), json={"key": f" {KEY}\n"})
    assert saved.status_code == 200
    first = saved.json()["data"]
    assert set(first) == {"provider", "savedAt"}
    assert (
        await provider_key_service.read(session, project.id, Provider.OPENAI)
    ) == KEY

    replaced = await client.put(_path(project, "openai"), json={"key": "sk-second"})
    assert replaced.json()["data"]["savedAt"] >= first["savedAt"]
    listed = await client.get(_path(project))
    assert listed.json()["data"] == [replaced.json()["data"]]
    assert (
        await provider_key_service.read(session, project.id, Provider.OPENAI)
    ) == "sk-second"

    assert (await client.delete(_path(project, "openai"))).status_code == 200
    assert (await client.get(_path(project))).json()["data"] == []
    assert (await client.delete(_path(project, "openai"))).status_code == 404


@pytest.mark.parametrize("provider", list(Provider))
async def test_every_provider_can_have_a_key(client, project, provider):
    saved = await client.put(_path(project, provider), json={"key": KEY})
    assert saved.status_code == 200
    assert saved.json()["data"]["provider"] == provider


async def test_the_key_never_appears_anywhere(client, session, project, caplog):
    responses = [
        await client.put(_path(project, "openai"), json={"key": KEY}),
        await client.get(_path(project)),
        # Each of these is refused, and a refusal is logged.
        await client.put(_path(project, "openai"), json={"key": KEY + " x"}),
        await client.put(_path(project, "openai"), json={"key": KEY * 50}),
        await client.put(_path(project, "other"), json={"key": KEY}),
        await client.put(_path(project, "openai"), json={"kee": KEY}),
    ]

    assert [r.status_code for r in responses] == [200, 200, 422, 422, 422, 422]
    row = (await session.execute(select(ProviderKey.__table__))).one()
    logged = [record.__dict__ for record in caplog.records]
    assert logged
    for place in (*(r.text for r in responses), str(row), str(logged)):
        assert KEY not in place


@pytest.mark.parametrize("key", ["", "   ", "sk one", "sk\r\nX: 1", "ské", "sk\0"])
async def test_a_key_must_fit_in_a_header(client, project, key):
    response = await client.put(_path(project, "openai"), json={"key": key})

    assert response.status_code == 422
    assert [error["field"] for error in response.json()["errors"]] == ["key"]


async def test_a_key_copied_to_another_row_cannot_be_read(session, project):
    other = await create_project(session)
    for owner, provider in (
        (project, Provider.OPENAI),
        (project, Provider.GEMINI),
        (other, Provider.OPENAI),
    ):
        await provider_key_service.save(session, owner.id, provider, KEY)
    stolen = await session.scalar(
        select(ProviderKey.encrypted_key).where(
            ProviderKey.project_id == project.id,
            ProviderKey.provider == Provider.OPENAI,
        )
    )
    await session.execute(update(ProviderKey).values(encrypted_key=stolen))
    await session.commit()

    assert await provider_key_service.read(session, project.id, Provider.OPENAI) == KEY
    for owner, provider in ((project, Provider.GEMINI), (other, Provider.OPENAI)):
        with pytest.raises(DecryptionError):
            await provider_key_service.read(session, owner.id, provider)


async def test_the_same_key_is_never_encrypted_the_same_way(session, project):
    async def save() -> bytes:
        saved = await provider_key_service.save(
            session, project.id, Provider.OPENAI, KEY
        )
        return saved.encrypted_key

    assert await save() != await save()


async def _run_script(*encryption_keys: str, options=()) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "scripts.reencrypt_provider_keys",
        *options,
        cwd=ROOT_DIR,
        env={**os.environ, "ENCRYPTION_KEYS": ",".join(encryption_keys)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await asyncio.wait_for(process.communicate(), 60)
    return process.returncode, output.decode()


async def test_the_encryption_key_can_be_replaced(session, project, monkeypatch):
    async def read() -> str | None:
        return await provider_key_service.read(session, project.id, Provider.OPENAI)

    saved = await provider_key_service.save(session, project.id, Provider.OPENAI, KEY)
    _use_encryption_keys(monkeypatch, NEW, OLD)
    assert await read() == KEY

    # Without the old key, the script must leave everything as it was.
    code, output = await _run_script(NEW)
    assert code == 1 and "Nothing changed" in output
    assert await read() == KEY

    code, output = await _run_script(NEW, OLD)
    assert code == 0, output
    _use_encryption_keys(monkeypatch, NEW)
    assert await read() == KEY
    [after] = await provider_key_service.list_all(session, project.id)
    await session.refresh(after)
    assert after.updated_at == saved.updated_at


async def test_unreadable_keys_are_listed_and_removed_only_on_request(
    session, project, monkeypatch
):
    """An abandoned key must not stop the others from being re-encrypted."""
    lost = base64.b64encode(bytes([9]) * 32).decode()
    _use_encryption_keys(monkeypatch, lost)
    await provider_key_service.save(session, project.id, Provider.GEMINI, KEY)
    _use_encryption_keys(monkeypatch, OLD)
    await provider_key_service.save(session, project.id, Provider.OPENAI, KEY)

    code, output = await _run_script(NEW, OLD)
    assert code == 1
    assert f"{project.id} gemini" in output
    assert f"{project.id} openai" not in output
    assert len(await provider_key_service.list_all(session, project.id)) == 2
    assert await provider_key_service.read(session, project.id, Provider.OPENAI) == KEY

    code, output = await _run_script(NEW, OLD, options=["--remove-unreadable"])
    assert code == 0, output
    _use_encryption_keys(monkeypatch, NEW)
    [left] = await provider_key_service.list_all(session, project.id)
    assert left.provider == Provider.OPENAI
    assert await provider_key_service.read(session, project.id, Provider.OPENAI) == KEY


async def test_keys_are_not_removed_when_no_encryption_key_is_set(session, project):
    await provider_key_service.save(session, project.id, Provider.OPENAI, KEY)

    code, output = await _run_script(options=["--remove-unreadable"])

    assert code == 1
    assert "ENCRYPTION_KEYS isn't set" in output
    assert len(await provider_key_service.list_all(session, project.id)) == 1


async def test_saving_needs_an_encryption_key(client, project, monkeypatch):
    _use_encryption_keys(monkeypatch)

    response = await client.put(_path(project, "openai"), json={"key": KEY})

    assert response.status_code == 503
    assert response.json()["error"] == "encryption_not_configured"
    assert (await client.get(_path(project))).status_code == 200


@pytest.mark.parametrize("keys", ["not base64!", "c2hvcnQ=", f"{OLD},c2hvcnQ="])
def test_a_bad_encryption_key_stops_the_app_without_being_shown(keys):
    with pytest.raises(ValueError, match="ENCRYPTION_KEYS") as error:
        Config(ENCRYPTION_KEYS=keys)

    assert keys not in str(error.value)
