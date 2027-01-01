import asyncio
import base64
import os
import sys

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import select, update

from api.v1.models import Connection, Project, Provider
from api.v1.services.connection import connection_service
from api.v1.services.providers.service import ProviderService
from api.v1.utils.config import Config, config
from api.v1.utils.encryption import DecryptionError, encrypt
from tests.conftest import ROOT_DIR
from tests.factories import create_project, sign_in_as

KEY = "sk-test-51f0c2a9"
ADDRESS = "https://models.example.com/v1"
CUSTOM = {"provider": "custom", "baseUrl": ADDRESS}
OLD, NEW = (base64.b64encode(bytes([n]) * 32).decode() for n in (0, 1))


@pytest.fixture
async def project(client, session) -> Project:
    """A project whose owner is signed in."""
    created = await create_project(session)
    await sign_in_as(client, session, created.owner_id)
    return created


def _path(project, name: str = "") -> str:
    return f"/api/v1/projects/{project.id}/connections{name and '/' + name}"


def _use_encryption_keys(monkeypatch, *keys: str) -> None:
    monkeypatch.setattr(config, "ENCRYPTION_KEYS", SecretStr(",".join(keys)))


async def _read_key(session, project_id, name: str) -> str | None:
    access = await connection_service.read(session, project_id, name)
    return access and access.key


async def test_a_key_can_be_saved_replaced_and_removed(client, session, project):
    saved = await client.put(
        _path(project, "openai"), json={"provider": "openai", "key": f" {KEY}\n"}
    )
    assert saved.status_code == 200
    first = saved.json()["data"]
    assert set(first) == {"name", "provider", "baseUrl", "hasKey", "savedAt"}
    assert (await _read_key(session, project.id, Provider.OPENAI)) == KEY

    replaced = await client.put(
        _path(project, "openai"), json={"provider": "openai", "key": "sk-second"}
    )
    assert replaced.json()["data"]["savedAt"] >= first["savedAt"]
    listed = await client.get(_path(project))
    assert listed.json()["data"] == [replaced.json()["data"]]
    assert (await _read_key(session, project.id, Provider.OPENAI)) == "sk-second"

    assert (await client.delete(_path(project, "openai"))).status_code == 200
    assert (await client.get(_path(project))).json()["data"] == []
    assert (await client.delete(_path(project, "openai"))).status_code == 404


@pytest.mark.parametrize("provider", list(Provider))
async def test_every_provider_can_have_a_key(client, project, provider):
    saved = await client.put(
        _path(project, provider),
        json={
            "provider": provider,
            "key": KEY,
            "baseUrl": ADDRESS if provider is Provider.CUSTOM else None,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["data"]["provider"] == provider


async def test_the_key_never_appears_anywhere(client, session, project, caplog):
    responses = [
        await client.put(
            _path(project, "openai"), json={"provider": "openai", "key": KEY}
        ),
        await client.get(_path(project)),
        # Each of these is refused, and a refusal is logged.
        await client.put(
            _path(project, "openai"), json={"provider": "openai", "key": KEY + " x"}
        ),
        await client.put(
            _path(project, "openai"), json={"provider": "openai", "key": KEY * 50}
        ),
        await client.put(
            _path(project, "openai"), json={"provider": "other", "key": KEY}
        ),
        await client.put(
            _path(project, "openai"), json={"provider": "openai", "kee": KEY}
        ),
    ]

    assert [r.status_code for r in responses] == [200, 200, 422, 422, 422, 422]
    row = (await session.execute(select(Connection.__table__))).one()
    logged = [record.__dict__ for record in caplog.records]
    assert logged
    for place in (*(r.text for r in responses), str(row), str(logged)):
        assert KEY not in place


@pytest.mark.parametrize("key", ["", "   ", "sk one", "sk\r\nX: 1", "ské", "sk\0"])
async def test_a_key_must_fit_in_a_header(client, project, key):
    response = await client.put(
        _path(project, "openai"), json={"provider": "openai", "key": key}
    )

    assert response.status_code == 422
    assert [error["field"] for error in response.json()["errors"]] == ["key"]


async def test_a_key_copied_to_another_row_cannot_be_read(session, project):
    other = await create_project(session)
    for owner, provider in (
        (project, Provider.OPENAI),
        (project, Provider.GEMINI),
        (other, Provider.OPENAI),
    ):
        await connection_service.save(session, owner.id, provider, provider, key=KEY)
    stolen = await session.scalar(
        select(Connection.encrypted_key).where(
            Connection.project_id == project.id,
            Connection.provider == Provider.OPENAI,
        )
    )
    await session.execute(update(Connection).values(encrypted_key=stolen))
    await session.commit()

    assert await _read_key(session, project.id, Provider.OPENAI) == KEY
    for owner, provider in ((project, Provider.GEMINI), (other, Provider.OPENAI)):
        with pytest.raises(DecryptionError):
            await _read_key(session, owner.id, provider)


async def test_the_same_key_is_never_encrypted_the_same_way(session, project):
    async def save() -> bytes:
        saved = await connection_service.save(
            session, project.id, Provider.OPENAI, Provider.OPENAI, key=KEY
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
        return await _read_key(session, project.id, Provider.OPENAI)

    saved = await connection_service.save(
        session, project.id, Provider.OPENAI, Provider.OPENAI, key=KEY
    )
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
    [after] = await connection_service.list_all(session, project.id)
    await session.refresh(after)
    assert after.updated_at == saved.updated_at


async def test_unreadable_keys_are_listed_and_removed_only_on_request(
    session, project, monkeypatch
):
    """An abandoned key must not stop the others from being re-encrypted."""
    lost = base64.b64encode(bytes([9]) * 32).decode()
    _use_encryption_keys(monkeypatch, lost)
    await connection_service.save(
        session, project.id, Provider.GEMINI, Provider.GEMINI, key=KEY
    )
    _use_encryption_keys(monkeypatch, OLD)
    await connection_service.save(
        session, project.id, Provider.OPENAI, Provider.OPENAI, key=KEY
    )

    code, output = await _run_script(NEW, OLD)
    assert code == 1
    assert f"{project.id} gemini" in output
    assert f"{project.id} openai" not in output
    assert len(await connection_service.list_all(session, project.id)) == 2
    assert await _read_key(session, project.id, Provider.OPENAI) == KEY

    code, output = await _run_script(NEW, OLD, options=["--remove-unreadable"])
    assert code == 0, output
    _use_encryption_keys(monkeypatch, NEW)
    [left] = await connection_service.list_all(session, project.id)
    assert left.provider == Provider.OPENAI
    assert await _read_key(session, project.id, Provider.OPENAI) == KEY


async def test_keys_are_not_removed_when_no_encryption_key_is_set(session, project):
    await connection_service.save(
        session, project.id, Provider.OPENAI, Provider.OPENAI, key=KEY
    )

    code, output = await _run_script(options=["--remove-unreadable"])

    assert code == 1
    assert "ENCRYPTION_KEYS isn't set" in output
    assert len(await connection_service.list_all(session, project.id)) == 1


async def test_saving_needs_an_encryption_key(client, project, monkeypatch):
    _use_encryption_keys(monkeypatch)

    response = await client.put(
        _path(project, "openai"), json={"provider": "openai", "key": KEY}
    )

    assert response.status_code == 503
    assert response.json()["error"] == "encryption_not_configured"
    assert (await client.get(_path(project))).status_code == 200


@pytest.mark.parametrize("keys", ["not base64!", "c2hvcnQ=", f"{OLD},c2hvcnQ="])
def test_a_bad_encryption_key_stops_the_app_without_being_shown(keys):
    with pytest.raises(ValueError, match="ENCRYPTION_KEYS") as error:
        Config(ENCRYPTION_KEYS=keys)

    assert keys not in str(error.value)


async def test_a_key_saved_before_connections_had_names_still_opens(session, project):
    session.add(
        Connection(
            project_id=project.id,
            name="openai",
            provider=Provider.OPENAI,
            encrypted_key=encrypt(KEY, f"provider_key:{project.id}:openai"),
        )
    )
    await session.commit()

    assert await _read_key(session, project.id, "openai") == KEY


async def test_a_custom_service_is_saved_with_its_address(client, session, project):
    saved = await client.put(
        _path(project, "my-server"), json={**CUSTOM, "baseUrl": f" {ADDRESS}/ "}
    )
    assert saved.status_code == 200
    data = saved.json()["data"]
    assert (data["name"], data["baseUrl"]) == ("my-server", ADDRESS)
    assert data["hasKey"] is False

    access = await connection_service.read(session, project.id, "my-server")
    assert (access.provider, access.key, access.base_url) == ("custom", None, ADDRESS)


async def test_a_new_address_never_gets_the_old_key(client, session, project):
    path = _path(project, "my-server")
    await client.put(path, json={**CUSTOM, "key": KEY})
    moved = await client.put(path, json={**CUSTOM, "baseUrl": "https://b.example/v1"})

    assert moved.json()["data"]["hasKey"] is False
    assert await _read_key(session, project.id, "my-server") is None


async def test_a_key_is_unreadable_if_its_address_changes_in_the_database(
    client, session, project
):
    await client.put(_path(project, "my-server"), json={**CUSTOM, "key": KEY})
    await session.execute(update(Connection).values(base_url="https://b.example/v1"))
    await session.commit()

    with pytest.raises(DecryptionError):
        await _read_key(session, project.id, "my-server")


@pytest.mark.parametrize(
    "name, body",
    [
        ("x", {"provider": "custom"}),
        ("x", {"provider": "openai"}),
        ("x", {"provider": "openai", "key": KEY, "baseUrl": ADDRESS}),
        ("Bad Name", CUSTOM),
        ("a" * 51, CUSTOM),
        # It would look like the real OpenAI.
        ("openai", CUSTOM),
        *(
            ("x", {"provider": "custom", "baseUrl": address})
            for address in (
                "ftp://a.example",
                "https://",
                "a.example/v1",
                "https://user:password@a.example",
                "https://a.example/v1?key=1",
                "https://a.example/v1#part",
                "https://a.example:99999",
                "https://a.example/a b",
                "https://a..example/v1",
                f"https://{'a' * 64}.example/v1",
                "https://999.1.1.1/v1",
            )
        ),
    ],
)
async def test_a_connection_that_makes_no_sense_is_refused(client, project, name, body):
    assert (await client.put(_path(project, name), json=body)).status_code == 422
    assert (await client.get(_path(project))).json()["data"] == []


HOSTS = {
    Provider.OPENAI: "api.openai.com",
    Provider.GEMINI: "generativelanguage.googleapis.com",
    Provider.ANTHROPIC: "api.anthropic.com",
    Provider.CUSTOM: "models.example.com",
}
WRONG_KEY = {
    Provider.OPENAI: (401, {"error": {"code": "invalid_api_key", "message": KEY}}),
    Provider.GEMINI: (400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}),
    Provider.ANTHROPIC: (401, {"error": {"type": "authentication_error"}}),
    Provider.CUSTOM: (401, ["not the usual shape"]),
}


@pytest.mark.parametrize("provider", list(Provider))
async def test_a_key_the_provider_calls_wrong_isnt_saved(
    client, project, provider_replies, provider
):
    body = {"provider": provider, "key": KEY}
    if provider is Provider.CUSTOM:
        body["baseUrl"] = ADDRESS
    path = _path(project, "mine")
    status, reply = WRONG_KEY[provider]
    provider_replies[HOSTS[provider]] = httpx2.Response(status, json=reply)

    refused = await client.put(path, json=body)

    assert refused.status_code == 422
    assert refused.json()["error"] == "key_refused"
    assert KEY not in refused.text
    assert (await client.get(_path(project))).json()["data"] == []

    # Anything else may pass, or says nothing about the key.
    for status in (403, 404, 429, 500):
        provider_replies[HOSTS[provider]] = httpx2.Response(status, json={})
        assert (await client.put(path, json=body)).status_code == 200


async def test_an_openai_key_limited_to_some_models_is_saved(
    client, project, provider_replies
):
    limited = {"error": {"code": None, "message": "Missing scopes: api.model.read"}}
    provider_replies["api.openai.com"] = httpx2.Response(401, json=limited)
    saved = await client.put(
        _path(project, "openai"), json={"provider": "openai", "key": KEY}
    )
    assert saved.status_code == 200


@pytest.mark.parametrize("change", ["first save", "newer save", "removal"])
async def test_a_slow_save_doesnt_undo_a_newer_change(
    client, project, monkeypatch, change
):
    """The provider can take seconds to check a key."""
    path = _path(project, "my-server")
    newer = {**CUSTOM, "baseUrl": "https://newer.example/v1"}
    if change != "first save":
        await client.put(path, json=CUSTOM)
    checking, finish = asyncio.Event(), asyncio.Event()
    check = ProviderService.check_key

    async def slow_check(self, access):
        if access.base_url == "https://slow.example/v1":
            checking.set()
            await finish.wait()
        await check(self, access)

    monkeypatch.setattr(ProviderService, "check_key", slow_check)
    slow = asyncio.create_task(
        client.put(path, json={**CUSTOM, "baseUrl": "https://slow.example/v1"})
    )
    await asyncio.wait_for(checking.wait(), 10)
    if change == "removal":
        await client.delete(path)
    else:
        await client.put(path, json=newer)
    finish.set()

    refused = await slow
    assert refused.status_code == 409
    assert refused.json()["error"] == "connection_changed"
    left = (await client.get(_path(project))).json()["data"]
    assert [c["baseUrl"] for c in left] == (
        [] if change == "removal" else ["https://newer.example/v1"]
    )
