from api.v1.services import health


async def test_health_reports_the_database(client):
    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"]["status"] == "ok"


async def test_health_is_503_without_leaking_the_reason(client, monkeypatch):
    def broken_query(_):
        raise RuntimeError("could not reach db.internal")

    monkeypatch.setattr(health, "text", broken_query)

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json() == {
        "status": "down",
        "checks": {"database": {"status": "error"}},
    }
