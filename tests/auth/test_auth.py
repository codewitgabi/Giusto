import asyncio
import json
import sys
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from api.v1.models import AuthAttempt, User, UserSession
from api.v1.models.base import utc_now
from api.v1.services import auth
from api.v1.services.auth import auth_service
from api.v1.utils.config import Config, config
from tests.conftest import ROOT_DIR, WEB_APP

EMAIL = "ada@example.com"
PASSWORD = "correct horse battery"
CREDENTIALS = {"email": EMAIL, "password": PASSWORD}
WRONG = {"email": EMAIL, "password": "wrong horse battery"}


@pytest.fixture
async def user(session) -> User:
    return await auth_service.create_user(session, EMAIL, PASSWORD)


@pytest.fixture
def open_sign_up(monkeypatch):
    monkeypatch.setattr(config, "ALLOW_SIGN_UP", True)


def new_client(app, address: str = "127.0.0.1") -> AsyncClient:
    """Another browser, which can be somewhere else."""
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 1)),
        base_url="https://testserver",
        headers={"Origin": WEB_APP},
    )


async def sign_in(client, credentials=CREDENTIALS):
    return await client.post("/api/v1/auth/sign-in", json=credentials)


async def is_signed_in(client) -> bool:
    return (await client.get("/api/v1/auth/me")).status_code == 200


async def test_signing_up_signs_in_and_signing_out_ends_it(client, open_sign_up):
    created = await client.post(
        "/api/v1/auth/sign-up", json={**CREDENTIALS, "email": "Ada@Example.com"}
    )
    assert created.status_code == 201
    assert set(created.json()["data"]) == {"id", "email", "createdAt"}
    me = await client.get("/api/v1/auth/me")
    assert me.json()["data"]["email"] == EMAIL
    token = client.cookies["giusto_session"]

    assert (await client.post("/api/v1/auth/sign-out")).status_code == 200

    assert "giusto_session" not in client.cookies
    # A copy of the cookie is useless too.
    client.cookies.set("giusto_session", token)
    response = await client.get("/api/v1/auth/me")
    assert response.status_code == 401
    assert response.json()["error"] == "not_signed_in"


async def test_sign_up_is_closed_by_default(client, session):
    assert Config.model_fields["ALLOW_SIGN_UP"].default is False

    response = await client.post("/api/v1/auth/sign-up", json=CREDENTIALS)

    assert response.status_code == 403
    assert response.json()["error"] == "sign_up_closed"
    assert await session.scalar(select(func.count()).select_from(User)) == 0


async def test_an_email_has_one_account(client, user, open_sign_up):
    response = await client.post(
        "/api/v1/auth/sign-up", json={**CREDENTIALS, "email": EMAIL.upper()}
    )

    assert response.status_code == 409
    assert response.json()["error"] == "email_taken"


@pytest.mark.parametrize(
    "field, value",
    [
        ("email", "ada"),
        ("password", "hunter2"),
        ("password", "x" * 129),
        ("password", "x" * 12 + "\ud800"),
    ],
)
async def test_sign_up_checks_its_fields(client, open_sign_up, caplog, field, value):
    response = await client.post(
        "/api/v1/auth/sign-up",
        # Python's own JSON can hold half a character pair; httpx's can't.
        content=json.dumps({**CREDENTIALS, field: value}),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert [error["field"] for error in response.json()["errors"]] == [field]
    if field == "password":
        assert value not in response.text + str([r.__dict__ for r in caplog.records])


async def test_the_cookie_is_kept_from_scripts_and_other_sites(client, user):
    cookie = (await sign_in(client)).headers["set-cookie"].lower()

    for attribute in ("httponly", "secure", "samesite=lax", "path=/"):
        assert attribute in cookie
    assert "domain" not in cookie


async def test_secrets_are_stored_only_as_hashes(client, session, user):
    await sign_in(client)

    saved = await session.scalar(select(UserSession.token_hash))
    assert client.cookies["giusto_session"] != saved
    assert user.password_hash.startswith("$argon2id$")


async def test_a_wrong_password_and_an_unknown_email_look_the_same(client, user):
    wrong = await sign_in(client, WRONG)
    unknown = await sign_in(client, {**WRONG, "email": "bob@example.com"})

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert wrong.json()["error"] == "wrong_credentials"
    assert not await is_signed_in(client)


async def test_an_expired_session_ends_and_is_cleaned_up(client, session, user):
    await sign_in(client)
    await session.execute(update(UserSession).values(expires_at=utc_now()))
    await session.commit()

    assert not await is_signed_in(client)

    await sign_in(client)
    assert await session.scalar(select(func.count()).select_from(UserSession)) == 1


async def test_signing_out_everywhere_ends_only_your_sessions(
    app, client, session, user
):
    await auth_service.create_user(session, "bob@example.com", PASSWORD)
    async with new_client(app) as phone, new_client(app) as bob:
        await sign_in(client)
        await sign_in(phone)
        await sign_in(bob, {**CREDENTIALS, "email": "bob@example.com"})

        response = await client.post("/api/v1/auth/sign-out-everywhere")

        assert response.status_code == 200
        assert not await is_signed_in(phone)
        assert await is_signed_in(bob)


async def test_guesses_sent_together_cannot_pass_the_limit(client, user, monkeypatch):
    monkeypatch.setattr(auth, "MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS", 3)

    responses = await asyncio.gather(*(sign_in(client, WRONG) for _ in range(6)))

    assert sorted(r.status_code for r in responses) == [401] * 3 + [429] * 3
    blocked = await sign_in(client)
    assert blocked.json()["error"] == "too_many_attempts"
    assert 0 < int(blocked.headers["Retry-After"]) <= 900


async def test_guesses_elsewhere_do_not_lock_the_owner_out(
    app, client, user, monkeypatch
):
    monkeypatch.setattr(auth, "MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS", 1)
    monkeypatch.setattr(auth, "MAX_SIGN_INS_PER_EMAIL", 3)
    async with new_client(app, "203.0.113.1") as stranger:
        await sign_in(stranger, WRONG)
        assert (await sign_in(stranger, WRONG)).status_code == 429
    assert (await sign_in(client)).status_code == 200

    # Many addresses together do reach the limit for the email.
    for n in (2, 3):
        async with new_client(app, f"203.0.113.{n}") as stranger:
            await sign_in(stranger, WRONG)
    assert (await sign_in(client)).status_code == 429


async def test_one_address_cannot_try_many_accounts(client, user, monkeypatch):
    monkeypatch.setattr(auth, "MAX_SIGN_INS_PER_ADDRESS", 3)

    responses = await asyncio.gather(
        *(sign_in(client, {**WRONG, "email": f"{n}@example.com"}) for n in range(6))
    )

    assert sorted(r.status_code for r in responses) == [401] * 3 + [429] * 3


@pytest.mark.parametrize(
    "first, second, same",
    [
        ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", True),
        ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
        ("::ffff:203.0.113.1", "203.0.113.1", True),
    ],
)
async def test_one_ipv6_network_counts_as_one_address(
    app, user, monkeypatch, first, second, same
):
    monkeypatch.setattr(auth, "MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS", 1)
    async with new_client(app, first) as one, new_client(app, second) as other:
        assert (await sign_in(one, WRONG)).status_code == 401
        assert (await sign_in(other, WRONG)).status_code == (429 if same else 401)


async def test_sign_ups_are_limited(app, client, user, open_sign_up, monkeypatch):
    monkeypatch.setattr(auth, "MAX_SIGN_UPS_PER_ADDRESS", 2)

    async def sign_up(browser, email):
        response = await browser.post(
            "/api/v1/auth/sign-up", json={**CREDENTIALS, "email": email}
        )
        return response.status_code

    # Finding out that an email is taken counts too.
    assert await sign_up(client, EMAIL) == 409
    assert await sign_up(client, "bob@example.com") == 201
    assert await sign_up(client, "eve@example.com") == 429
    # Signing in has limits of its own.
    assert (await sign_in(client)).status_code == 200
    async with new_client(app, "203.0.113.1") as elsewhere:
        assert await sign_up(elsewhere, "eve@example.com") == 201


async def test_signing_in_again_ends_the_browsers_old_session(client, session, user):
    await sign_in(client)
    old = client.cookies["giusto_session"]

    await sign_in(client)

    assert client.cookies["giusto_session"] != old
    assert await session.scalar(select(func.count()).select_from(UserSession)) == 1


async def test_old_attempts_are_forgotten(client, session, user, monkeypatch):
    monkeypatch.setattr(auth, "MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS", 1)
    await sign_in(client, WRONG)
    await session.execute(
        update(AuthAttempt).values(created_at=utc_now() - timedelta(minutes=16))
    )
    await session.commit()

    assert (await sign_in(client)).status_code == 200
    assert await session.scalar(select(func.count()).select_from(AuthAttempt)) == 0


async def test_resetting_a_password_signs_out_everywhere(client, session, user):
    await sign_in(client)

    await auth_service.reset_password(session, EMAIL, "a brand new password")

    assert not await is_signed_in(client)
    for _ in range(auth.MAX_SIGN_INS_PER_EMAIL_AND_ADDRESS):
        assert (await sign_in(client)).status_code == 401
    assert (await sign_in(client)).status_code == 429
    # Another reset lets the owner in at once.
    await auth_service.reset_password(session, EMAIL, "a brand new password")
    new = {"email": EMAIL, "password": "a brand new password"}
    assert (await sign_in(client, new)).status_code == 200


async def test_a_reset_stops_a_sign_in_that_is_under_way(
    client, session, user, monkeypatch
):
    async def verify_then_reset(*args):
        await auth_service.reset_password(session, EMAIL, "a brand new password")
        return True

    monkeypatch.setattr(auth, "verify_password", verify_then_reset)

    assert (await sign_in(client)).status_code == 401
    assert await session.scalar(select(func.count()).select_from(UserSession)) == 0


@pytest.mark.parametrize(
    "origin, status",
    [
        (WEB_APP, 200),
        ("https://testserver", 200),
        ("https://evil.example", 403),
        ("null", 403),
        (None, 403),
    ],
)
async def test_other_sites_cannot_make_changes(client, user, origin, status):
    await sign_in(client)
    del client.headers["Origin"]
    headers = {"Origin": origin} if origin else {}

    response = await client.post("/api/v1/auth/sign-out-everywhere", headers=headers)

    assert response.status_code == status
    assert await is_signed_in(client) is (status == 403)


def test_every_origin_must_be_named():
    with pytest.raises(ValueError, match="ALLOWED_ORIGINS"):
        Config(ALLOWED_ORIGINS="*")


async def _run_script(name: str, email: str, password: str) -> tuple[int, str]:
    """Run an account script, answering its password prompts."""
    code = (
        "import getpass, runpy, sys;"
        f"getpass.getpass = lambda prompt: {password!r};"
        f"sys.argv = ['script', {email!r}];"
        f"runpy.run_module('scripts.{name}', run_name='__main__')"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        cwd=ROOT_DIR,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await asyncio.wait_for(process.communicate(), 60)
    return process.returncode, output.decode()


async def test_the_scripts_create_an_account_and_reset_its_password(client):
    code, output = await _run_script("create_user", "Ada@Example.com", PASSWORD)
    assert code == 0, output
    assert PASSWORD not in output
    assert (await sign_in(client)).status_code == 200

    (again, output), (short, _) = await asyncio.gather(
        _run_script("create_user", EMAIL, PASSWORD),
        _run_script("reset_password", EMAIL, "short"),
    )
    assert again == short == 1
    assert "already has this email" in output

    code, output = await _run_script("reset_password", EMAIL, "a brand new password")
    assert code == 0, output
    assert not await is_signed_in(client)
