"""Connecting to the MQTT broker."""

import asyncio
import contextlib
import logging
import socket
from pathlib import Path

import confuse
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

    assert "no answer within 0.3 sec" in caplog.text


async def test_socket_timeout_is_not_reported_as_no_answer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = make_service(tmp_path, "")
    attempts = 0

    async def time_out(*_args: object, **_kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        raise TimeoutError("timed out")  # As socket.create_connection does.

    service._mqtt.asyncio_connect = time_out  # type: ignore[method-assign,assignment]
    connecting = asyncio.create_task(service._connect_mqtt())
    await asyncio.wait({connecting}, timeout=0.5)
    connecting.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await connecting

    assert attempts == 1
    assert "Unable to connect to mqtt host 127.0.0.1: timed out" in caplog.text
    assert "no answer within" not in caplog.text


CONNACK = bytes([0x20, 0x02, 0x00, 0x00])  # MQTT 3.1.1, connection accepted


async def test_connects_when_the_first_answer_comes_too_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe_app, "MQTT_ANSWER_TIMEOUT", 0.3)
    connections = 0

    async def broker(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal connections
        connections += 1
        late = connections == 1
        await reader.read(1024)  # CONNECT
        if late:
            await asyncio.sleep(0.6)
        writer.write(CONNACK)
        await writer.drain()
        with contextlib.suppress(ConnectionError):
            while await reader.read(1024):
                pass
        writer.close()

    server = await asyncio.start_server(broker, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    service = make_service(tmp_path, f"  port: {port}\n")
    try:
        async with service._mqtt:
            await asyncio.wait_for(service._connect_mqtt(), timeout=6)
            assert service._mqtt.is_connected()
    finally:
        server.close()
