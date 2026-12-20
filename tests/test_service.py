"""The service against a real MQTT broker (see tests/mosquitto/compose.yaml)."""

from __future__ import annotations

import queue
import signal
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest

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
        try:
            while True:
                topic, value, _ = self.messages.get(timeout=timeout)
                if topic.endswith(topic_end) and value == payload:
                    return True
        except queue.Empty:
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


def start_service(
    tmp_path: Path, service_id: str, port: int = MQTT_PORT
) -> subprocess.Popen[str]:
    config = tmp_path / "probe.yaml"
    config.write_text(
        f"service:\n  id: {service_id}\n  log-level: DEBUG\n"
        f"mqtt:\n  host: {MQTT_HOST}\n  port: {port}\n"
        "probes:\n  dns:\n    - name: local\n      target-adr: 127.0.0.1\n"
        "      interval: 0.5\n      timeout: 0.2\n"
    )
    return subprocess.Popen(
        [sys.executable, "-m", "hanetprobe", str(config)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


ONLINE_STATE = "/ha_net_probe/state"


def test_sigterm_publishes_offline_state(tmp_path: Path, service_id: str) -> None:
    subscriber = Subscriber(f"homeassistant/binary_sensor/ha_net_probe_{service_id}/#")
    service = start_service(tmp_path, service_id)
    try:
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), "never online"

        service.send_signal(signal.SIGTERM)
        output, _ = service.communicate(timeout=10)

        assert service.returncode == 0, output
        assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=3), output
    finally:
        if service.poll() is None:
            service.kill()
        subscriber.close()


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


def test_offline_state_is_retained_after_sigterm(
    tmp_path: Path, service_id: str
) -> None:
    subscriber = Subscriber(f"homeassistant/binary_sensor/ha_net_probe_{service_id}/#")
    service = start_service(tmp_path, service_id)
    try:
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), "never online"
        assert retained_state(service_id) == "ON"

        service.send_signal(signal.SIGTERM)
        output, _ = service.communicate(timeout=10)

        assert retained_state(service_id) == "OFF", output
    finally:
        if service.poll() is None:
            service.kill()
        subscriber.close()


def test_sighup_restarts_and_keeps_running(tmp_path: Path, service_id: str) -> None:
    subscriber = Subscriber(f"homeassistant/binary_sensor/ha_net_probe_{service_id}/#")
    service = start_service(tmp_path, service_id)
    try:
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), "never online"

        service.send_signal(signal.SIGHUP)

        assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=5), "not offline"
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), "not restarted"
        assert service.poll() is None

        service.send_signal(signal.SIGTERM)
        output, _ = service.communicate(timeout=10)
        assert service.returncode == 0, output
    finally:
        if service.poll() is None:
            service.kill()
        subscriber.close()


def test_sigterm_while_broker_is_unreachable(tmp_path: Path, service_id: str) -> None:
    with socket.socket() as unused:
        unused.bind((MQTT_HOST, 0))
        closed_port = unused.getsockname()[1]
    service = start_service(tmp_path, service_id, port=closed_port)
    try:
        assert service.stdout is not None
        for line in service.stdout:
            if "Unable to connect" in line:
                break

        service.send_signal(signal.SIGTERM)
        output, _ = service.communicate(timeout=10)

        assert service.returncode == 0, output
    finally:
        if service.poll() is None:
            service.kill()


def test_repeated_signal_while_stopping(tmp_path: Path, service_id: str) -> None:
    subscriber = Subscriber(f"homeassistant/binary_sensor/ha_net_probe_{service_id}/#")
    service = start_service(tmp_path, service_id)
    try:
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), "never online"

        service.send_signal(signal.SIGINT)
        service.send_signal(signal.SIGINT)
        output, _ = service.communicate(timeout=10)

        assert service.returncode == 0, output
        assert retained_state(service_id) == "OFF", output
    finally:
        if service.poll() is None:
            service.kill()
        subscriber.close()
