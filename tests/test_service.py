"""The service against a real MQTT broker (see tests/mosquitto/compose.yaml)."""

from __future__ import annotations

import asyncio
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
import pytest

from hanetprobe import probe_app, publish

MQTT_HOST = "127.0.0.1"
MQTT_PORT = 18840

pytestmark = pytest.mark.broker


@pytest.fixture(autouse=True)
def require_broker() -> None:
    try:
        socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=1).close()
    except OSError:
        pytest.fail(
            f"No MQTT broker at {MQTT_HOST}:{MQTT_PORT}. Start the test broker with "
            "docker compose -f tests/mosquitto/compose.yaml up -d --wait"
        )


class Subscriber:
    """Collects (topic, payload, retain) from the broker on a background thread."""

    def __init__(self, topic: str) -> None:
        self.messages: queue.Queue[tuple[str, str, bool]] = queue.Queue()
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self._client.on_connect = lambda c, *_: c.subscribe(topic)
        self._client.on_message = lambda _c, _u, m: self.messages.put(
            (m.topic, m.payload.decode(), m.retain)
        )
        self._client.connect(MQTT_HOST, MQTT_PORT)
        self._client.loop_start()

    def wait_for(self, topic_end: str, payload: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                topic, value, _ = self.messages.get(timeout=remaining)
                if topic.endswith(topic_end) and value == payload:
                    return True
        except queue.Empty:
            pass
        return False

    def close(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()


@pytest.fixture
def service_id() -> Iterator[str]:
    service_id = f"test{uuid.uuid4().hex[:8]}"
    yield service_id
    # Clear the retained messages the service left behind.
    cleaner = Subscriber(f"homeassistant/+/ha_net_probe_{service_id}/#")
    topics = set()
    try:
        while True:
            topics.add(cleaner.messages.get(timeout=0.5)[0])
    except queue.Empty:
        pass
    for topic in topics:
        cleaner._client.publish(topic, b"", retain=True).wait_for_publish(2)
    cleaner.close()


class Service:
    """The service in a subprocess, its output read on a background thread."""

    def __init__(self, config: Path) -> None:
        self._process = subprocess.Popen(
            [sys.executable, "-m", "hanetprobe", str(config)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._lines: queue.Queue[str] = queue.Queue()
        self._output: list[str] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(line)

    @property
    def output(self) -> str:
        while not self._lines.empty():
            self._output.append(self._lines.get())
        return "".join(self._output)

    def wait_for_output(self, text: str, timeout: float) -> bool:
        if text in self.output:
            return True
        deadline = time.monotonic() + timeout
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                line = self._lines.get(timeout=remaining)
                self._output.append(line)
                if text in line:
                    return True
        except queue.Empty:
            pass
        return False

    def send_signal(self, sig: signal.Signals) -> None:
        self._process.send_signal(sig)

    @property
    def running(self) -> bool:
        return self._process.poll() is None

    def wait(self, timeout: float = 15) -> int:
        """Wait for the process to end and return its exit code."""
        try:
            returncode = self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
            pytest.fail(f"still running after {timeout} s:\n{self.output}")
        self._reader.join(timeout=2)
        return returncode

    def kill(self) -> None:
        if self.running:
            self._process.kill()
            self._process.wait()


def write_config(tmp_path: Path, service_id: str, port: int, probes: str) -> Path:
    config = tmp_path / "probe.yaml"
    config.write_text(
        f"service:\n  id: {service_id}\n  log-level: DEBUG\n"
        f"mqtt:\n  host: {MQTT_HOST}\n  port: {port}\n{probes}"
    )
    return config


DNS_PROBE = (
    "probes:\n  dns:\n    - name: local\n      target-adr: 127.0.0.1\n"
    "      interval: 0.5\n      timeout: 0.2\n"
)


@pytest.fixture
def start_service(tmp_path: Path, service_id: str) -> Iterator[Callable[..., Service]]:
    services: list[Service] = []

    def start(port: int = MQTT_PORT, probes: str = DNS_PROBE) -> Service:
        service = Service(write_config(tmp_path, service_id, port, probes))
        services.append(service)
        return service

    yield start
    for service in services:
        service.kill()


ONLINE_STATE = "/ha_net_probe/state"


def retained_state(service_id: str) -> str | None:
    """The retained online state, as a client connecting now would see it."""
    subscriber = Subscriber(
        f"homeassistant/binary_sensor/ha_net_probe_{service_id}{ONLINE_STATE}"
    )
    try:
        _, value, retain = subscriber.messages.get(timeout=2)
        return value if retain else None
    except queue.Empty:
        return None
    finally:
        subscriber.close()


@pytest.fixture
def subscriber(service_id: str) -> Iterator[Subscriber]:
    subscriber = Subscriber(f"homeassistant/binary_sensor/ha_net_probe_{service_id}/#")
    yield subscriber
    subscriber.close()


def test_sigterm_publishes_offline_state(
    start_service: Callable[..., Service], subscriber: Subscriber
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

    service.send_signal(signal.SIGTERM)

    assert service.wait() == 0, service.output
    assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=3), service.output


def test_offline_state_is_retained_after_sigterm(
    start_service: Callable[..., Service], subscriber: Subscriber, service_id: str
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output
    assert retained_state(service_id) == "ON"

    service.send_signal(signal.SIGTERM)
    service.wait()

    assert retained_state(service_id) == "OFF", service.output


def test_sighup_restarts_and_keeps_running(
    start_service: Callable[..., Service], subscriber: Subscriber
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

    service.send_signal(signal.SIGHUP)

    assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=5), service.output
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output
    assert service.running

    service.send_signal(signal.SIGTERM)
    assert service.wait() == 0, service.output


def test_sigterm_while_broker_is_unreachable(
    start_service: Callable[..., Service],
) -> None:
    with socket.socket() as unused:
        unused.bind((MQTT_HOST, 0))
        closed_port = unused.getsockname()[1]
    service = start_service(port=closed_port)
    assert service.wait_for_output("Unable to connect", timeout=10), service.output

    service.send_signal(signal.SIGTERM)

    assert service.wait() == 0, service.output


def test_exits_when_no_probes_are_configured(
    start_service: Callable[..., Service],
) -> None:
    service = start_service(probes="")

    assert service.wait(timeout=10) == 1, service.output
    assert "No probes configured" in service.output


def test_exits_with_error_on_configuration_error(tmp_path: Path) -> None:
    config = tmp_path / "probe.yaml"
    config.write_text("probes:\n  dns: []\n")  # mqtt.host is required
    service = Service(config)
    try:
        assert service.wait(timeout=10) == 1, service.output
        assert "Configuration error" in service.output
    finally:
        service.kill()


async def test_unexpected_error_still_publishes_offline_state(
    tmp_path: Path, service_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_args: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(publish.ProbePublisher, "send_state", fail)
    config = probe_app.load_configuration(
        str(write_config(tmp_path, service_id, MQTT_PORT, DNS_PROBE))
    )
    service = probe_app.ProbeService(asyncio.get_running_loop(), config)

    with pytest.RaisesGroup(RuntimeError, allow_unwrapped=True, flatten_subgroups=True):
        await asyncio.wait_for(service.run(), timeout=10)

    assert retained_state(service_id) == "OFF"


@pytest.fixture
def slow_offline_publish(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Hold the offline state publish open for a while; set when it starts."""
    started = asyncio.Event()
    send_state = publish.HassEntity.send_state

    async def slow(
        self: publish.HassEntity, value: Any, qos: int = 0, retain: bool = False
    ) -> None:
        if value == publish.HASS_STATE_DISCONNECTED:
            started.set()
            await asyncio.sleep(0.3)
        await send_state(self, value, qos, retain)

    monkeypatch.setattr(publish.HassEntity, "send_state", slow)
    return started


def in_process_service(tmp_path: Path, service_id: str) -> probe_app.ProbeService:
    config = probe_app.load_configuration(
        str(write_config(tmp_path, service_id, MQTT_PORT, DNS_PROBE))
    )
    return probe_app.ProbeService(asyncio.get_running_loop(), config)


async def test_second_stop_does_not_interrupt_offline_publish(
    tmp_path: Path,
    service_id: str,
    subscriber: Subscriber,
    slow_offline_publish: asyncio.Event,
) -> None:
    service = in_process_service(tmp_path, service_id)
    run = asyncio.create_task(service.run())
    assert await asyncio.to_thread(subscriber.wait_for, ONLINE_STATE, "ON", 10)

    service.stop()
    await asyncio.wait_for(slow_offline_publish.wait(), timeout=5)
    service.stop()
    await asyncio.wait_for(run, timeout=10)

    assert retained_state(service_id) == "OFF"


async def test_stop_during_offline_publish_after_an_error(
    tmp_path: Path,
    service_id: str,
    subscriber: Subscriber,
    slow_offline_publish: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing = asyncio.Event()

    async def fail(*_args: object) -> None:
        await failing.wait()
        raise RuntimeError("unexpected")

    monkeypatch.setattr(publish.ProbePublisher, "send_state", fail)
    service = in_process_service(tmp_path, service_id)
    run = asyncio.create_task(service.run())
    assert await asyncio.to_thread(subscriber.wait_for, ONLINE_STATE, "ON", 10)

    failing.set()
    await asyncio.wait_for(slow_offline_publish.wait(), timeout=5)
    service.stop()
    with pytest.RaisesGroup(RuntimeError, allow_unwrapped=True, flatten_subgroups=True):
        await asyncio.wait_for(run, timeout=10)

    assert retained_state(service_id) == "OFF"
