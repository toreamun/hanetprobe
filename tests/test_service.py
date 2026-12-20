"""The service against the test broker from tests/mosquitto/compose.yaml."""

from __future__ import annotations

import asyncio
import queue
import signal
import socket
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from hanetprobe import probe_app, publish

from .helpers import (
    MQTT_HOST,
    MQTT_PORT,
    ONLINE_STATE,
    CuttableProxy,
    Service,
    Subscriber,
    retained_state,
    write_service_config,
)

pytestmark = pytest.mark.broker

STOP_TIMEOUT = 10


@pytest.fixture(autouse=True)
def require_broker() -> None:
    try:
        socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=1).close()
    except OSError:
        pytest.fail(
            f"No MQTT broker at {MQTT_HOST}:{MQTT_PORT}. Start the test broker with "
            "docker compose -f tests/mosquitto/compose.yaml up -d --wait"
        )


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
        cleaner.clear(topic)
    cleaner.close()


@pytest.fixture
def start_service(tmp_path: Path, service_id: str) -> Iterator[Callable[[], Service]]:
    services: list[Service] = []

    def start() -> Service:
        service = Service(write_service_config(tmp_path, service_id))
        services.append(service)
        return service

    yield start
    for service in services:
        service.kill()


@pytest.fixture
def subscriber(service_id: str) -> Iterator[Subscriber]:
    subscriber = Subscriber(f"homeassistant/binary_sensor/ha_net_probe_{service_id}/#")
    yield subscriber
    subscriber.close()


def test_sigterm_publishes_offline_state(
    start_service: Callable[[], Service], subscriber: Subscriber
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

    service.send_signal(signal.SIGTERM)

    assert service.wait() == 0, service.output
    assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=3), service.output


def test_offline_state_is_retained_after_sigterm(
    start_service: Callable[[], Service], subscriber: Subscriber, service_id: str
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output
    assert retained_state(service_id) == "ON"

    service.send_signal(signal.SIGTERM)
    service.wait()

    assert retained_state(service_id) == "OFF", service.output


def test_sighup_restarts_and_keeps_running(
    start_service: Callable[[], Service], subscriber: Subscriber
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

    service.send_signal(signal.SIGHUP)

    assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=5), service.output
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output
    assert service.running

    service.send_signal(signal.SIGTERM)
    assert service.wait() == 0, service.output


def in_process_service(tmp_path: Path, service_id: str) -> probe_app.ProbeService:
    config = probe_app.load_configuration(
        str(write_service_config(tmp_path, service_id))
    )
    return probe_app.ProbeService(asyncio.get_running_loop(), config)


async def stopped(run: asyncio.Task[None]) -> None:
    """Fail unless the service run ends by itself, without leftover cancellation.

    asyncio.wait_for would cancel a run that hangs, and a stopping service ends
    normally when cancelled, so a hang would look like a stop.
    """
    done, _ = await asyncio.wait({run}, timeout=STOP_TIMEOUT)
    assert done, "the service did not stop"
    if run.exception() is None:
        # Not after an error: before Python 3.13, a TaskGroup whose task fails
        # after its body has ended leaves a cancellation on the parent task.
        assert run.cancelling() == 0
    run.result()


async def test_unexpected_error_still_publishes_offline_state(
    tmp_path: Path, service_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_args: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(publish.ProbePublisher, "send_state", fail)
    run = asyncio.create_task(in_process_service(tmp_path, service_id).run())

    with pytest.RaisesGroup(RuntimeError, allow_unwrapped=True, flatten_subgroups=True):
        await stopped(run)

    assert retained_state(service_id) == "OFF"


@pytest.fixture
def slow_offline_publish(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Hold the service's offline state publish open; set when it starts."""
    started = asyncio.Event()
    send_state = publish.HassEntity.send_state

    async def slow(
        self: publish.HassEntity, value: Any, qos: int = 0, retain: bool = False
    ) -> None:
        if (
            self.state_topic.endswith(ONLINE_STATE)
            and value == publish.HASS_STATE_DISCONNECTED
        ):
            started.set()
            await asyncio.sleep(0.3)
        await send_state(self, value, qos, retain)

    monkeypatch.setattr(publish.HassEntity, "send_state", slow)
    return started


async def test_second_stop_does_not_interrupt_offline_publish(
    tmp_path: Path,
    service_id: str,
    subscriber: Subscriber,
    slow_offline_publish: asyncio.Event,
) -> None:
    service = in_process_service(tmp_path, service_id)
    run = asyncio.create_task(service.run())
    assert await asyncio.to_thread(subscriber.wait_for, ONLINE_STATE, "ON", 10)
    assert not slow_offline_publish.is_set()

    service.stop()
    await asyncio.wait_for(slow_offline_publish.wait(), timeout=5)
    service.stop()
    await stopped(run)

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
    assert not slow_offline_publish.is_set()

    failing.set()
    await asyncio.wait_for(slow_offline_publish.wait(), timeout=5)
    service.stop()
    with pytest.RaisesGroup(RuntimeError, allow_unwrapped=True, flatten_subgroups=True):
        await stopped(run)

    assert retained_state(service_id) == "OFF"


def test_killed_service_leaves_offline_state_by_last_will(
    start_service: Callable[[], Service], subscriber: Subscriber, service_id: str
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

    service.kill()

    assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=5)
    assert retained_state(service_id) == "OFF"


def test_reconnects_after_connection_loss(
    tmp_path: Path, subscriber: Subscriber, service_id: str
) -> None:
    proxy = CuttableProxy()
    service = Service(write_service_config(tmp_path, service_id, proxy.port))
    try:
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

        proxy.cut()

        assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=10), service.output
        assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=20), service.output
        assert retained_state(service_id) == "ON"
    finally:
        service.kill()
        proxy.close()


def test_sighup_with_invalid_configuration_exits_with_error(
    start_service: Callable[[], Service], subscriber: Subscriber, tmp_path: Path
) -> None:
    service = start_service()
    assert subscriber.wait_for(ONLINE_STATE, "ON", timeout=10), service.output

    (tmp_path / "probe.yaml").write_text("probes:\n  dns: []\n")
    service.send_signal(signal.SIGHUP)

    assert service.wait() == 1, service.output
    assert "Configuration error" in service.output
    assert subscriber.wait_for(ONLINE_STATE, "OFF", timeout=3), service.output
