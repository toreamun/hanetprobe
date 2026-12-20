"""Connecting to the MQTT broker."""

import asyncio
import contextlib
import logging
import socket
from pathlib import Path

import confuse  # type: ignore
import pytest

from hanetprobe import probe_app

PROBES = "probes:\n  dns:\n    - name: a\n      target-adr: 192.0.2.53\n"


def make_service(tmp_path: Path, mqtt: str) -> probe_app.ProbeService:
    path = tmp_path / "probe.yaml"
    path.write_text(f"mqtt:\n  host: 127.0.0.1\n{mqtt}{PROBES}")
    return probe_app.ProbeService(
        asyncio.get_running_loop(), probe_app.load_configuration(str(path))
    )


@pytest.mark.parametrize(
    ("mqtt", "expected"), [("", 1.0), ("  connect-timeout: 2.5\n", 2.5)]
)
async def test_connect_timeout(tmp_path: Path, mqtt: str, expected: float) -> None:
    service = make_service(tmp_path, mqtt)

    assert service._mqtt.connect_timeout == expected


@pytest.mark.parametrize("value", ["0", "-1", ".inf"])
def test_invalid_connect_timeout(tmp_path: Path, value: str) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(f"mqtt:\n  host: 127.0.0.1\n  connect-timeout: {value}\n")

    with pytest.raises(confuse.ConfigError, match="connect-timeout"):
        probe_app.load_configuration(str(path))


async def test_broker_that_does_not_answer_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(probe_app, "MQTT_ANSWER_TIMEOUT", 0.3)
    # Accepts the connection, but never answers it.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        service = make_service(tmp_path, f"  port: {port}\n")
        caplog.set_level(logging.WARNING)

        async with service._mqtt:
            connecting = asyncio.create_task(service._connect_mqtt())
            # It keeps trying, so it is stopped after the first attempt.
            await asyncio.wait({connecting}, timeout=1)
            connecting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connecting

    assert "did not answer within 0.3 sec" in caplog.text
