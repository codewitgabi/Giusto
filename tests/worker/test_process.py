"""The worker as a real process, started and stopped the way a host does it."""

import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path

from api.v1.services.heartbeat import heartbeat_service

ROOT_DIR = Path(__file__).resolve().parents[2]
ON_WINDOWS = sys.platform == "win32"


async def _wait_until(condition, seconds: float = 30) -> None:
    async with asyncio.timeout(seconds):
        while not await condition():
            await asyncio.sleep(0.1)


async def test_worker_reports_in_and_shuts_down_cleanly():
    process = subprocess.Popen(
        [sys.executable, "worker.py"],
        cwd=ROOT_DIR,
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # Lets the test interrupt the worker without interrupting itself.
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if ON_WINDOWS else 0,
    )
    try:

        async def reported_in() -> bool:
            assert process.poll() is None, process.stdout.read().decode()
            return await heartbeat_service.count_running() == 1

        await _wait_until(reported_in)
        process.send_signal(signal.CTRL_BREAK_EVENT if ON_WINDOWS else signal.SIGTERM)
        output, _ = await asyncio.to_thread(process.communicate, timeout=15)
    finally:
        process.kill()

    assert process.returncode == 0, output.decode()
    assert b"Worker stopped" in output
    assert await heartbeat_service.count_running() == 0
