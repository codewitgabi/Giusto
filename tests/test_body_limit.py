"""No one can fill the server's memory with a large request."""

import pytest

from api.v1.middlewares.body_limit import MAX_BODY_BYTES


@pytest.mark.parametrize("says_its_size", [True, False])
async def test_a_large_body_is_refused_before_it_all_arrives(client, says_its_size):
    sent = 0

    async def large():
        nonlocal sent
        for _ in range(50):
            sent += 1
            yield b"[" * 1_000_000

    headers = {"Content-Type": "application/json"}
    if says_its_size:
        headers["Content-Length"] = "50000000"
    response = await client.post(
        "/api/v1/auth/sign-in", content=large(), headers=headers
    )

    assert response.status_code == 413
    assert response.json()["error"] == "body_too_large"
    # The web app couldn't read the answer without this.
    assert response.headers["Access-Control-Allow-Origin"]
    assert sent <= MAX_BODY_BYTES // 1_000_000 + 1


async def test_a_body_within_the_limit_is_read(client):
    text = "x" * (MAX_BODY_BYTES - 100)
    response = await client.post("/api/v1/auth/sign-in", json={"email": text})
    assert response.status_code == 422
