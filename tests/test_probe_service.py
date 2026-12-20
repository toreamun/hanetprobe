"""Stopping the service."""

import asyncio
from pathlib import Path

from hanetprobe import probe_app

CONFIG = "mqtt:\n  host: 127.0.0.1\nprobes:\n  dns:\n    - name: a\n      target-adr: 192.0.2.53\n"


async def test_second_stop_does_not_cancel_the_stopping_service(
    tmp_path: Path,
) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG)
    service = probe_app.ProbeService(
        asyncio.get_running_loop(), probe_app.load_configuration(str(path))
    )
    stopping = asyncio.Event()
    cancellations = 0

    async def run_until_stopped() -> None:
        nonlocal cancellations
        service._run_task = asyncio.current_task()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancellations += 1
        stopping.set()
        try:
            # Stands for publishing the offline state and disconnecting.
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            cancellations += 1

    task = asyncio.create_task(run_until_stopped())
    await asyncio.sleep(0)
    service.stop()
    await stopping.wait()
    service.stop()
    await task

    assert cancellations == 1
