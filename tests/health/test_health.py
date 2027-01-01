import pytest

from api.redis import redis_db
from api.v1.services import health
from api.v1.services.heartbeat import heartbeat_service


async def test_health_is_ok_when_everything_runs(client):
    await heartbeat_service.beat("worker-1")

    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert {check["status"] for check in body["checks"].values()} == {"ok"}
    assert set(body["checks"]) == {"database", "redis", "worker"}


async def test_health_is_degraded_without_a_worker(client):
    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["worker"] == {"status": "error", "latencyMs": None}
    assert body["checks"]["redis"]["status"] == "ok"


@pytest.fixture
async def unreachable_redis(monkeypatch):
    from redis.asyncio import Redis

    dead = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    monkeypatch.setattr(redis_db, "_client", dead)
    yield
    await dead.aclose()


async def test_health_is_degraded_without_redis(client, unreachable_redis, monkeypatch):
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 1)

    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["redis"] == {"status": "error", "latencyMs": None}
    assert body["checks"]["database"]["status"] == "ok"


async def test_health_is_down_without_leaking_the_reason(client, monkeypatch):
    def broken_query(_):
        raise RuntimeError("could not reach db.internal")

    monkeypatch.setattr(health, "text", broken_query)

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["status"] == "down"
    assert response.json()["checks"]["database"] == {
        "status": "error",
        "latencyMs": None,
    }
    assert "db.internal" not in response.text
