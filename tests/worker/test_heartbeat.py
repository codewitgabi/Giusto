from api.v1.services import heartbeat
from api.v1.services.heartbeat import heartbeat_service


async def test_a_worker_counts_until_it_is_removed():
    await heartbeat_service.beat("worker-1")
    await heartbeat_service.beat("worker-2")
    assert await heartbeat_service.count_running() == 2

    await heartbeat_service.remove("worker-1")
    assert await heartbeat_service.count_running() == 1


async def test_a_silent_worker_stops_counting(monkeypatch):
    await heartbeat_service.beat("worker-1")
    later = heartbeat.time.time() + heartbeat.EXPIRES_AFTER_SECONDS + 1

    monkeypatch.setattr(heartbeat.time, "time", lambda: later)

    assert await heartbeat_service.count_running() == 0
