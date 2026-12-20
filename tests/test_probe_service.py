"""Stopping the service."""

import asyncio
import contextlib
import itertools
from pathlib import Path

import box
import pytest

from hanetprobe import probe_app, publish

from .conftest import FakeMqtt, ScriptedProbe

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


async def test_reconnect_after_stop_does_not_publish_online_state(
    tmp_path: Path,
) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG)
    mqtt = FakeMqtt()
    service = probe_app.ProbeService(
        asyncio.get_running_loop(), probe_app.load_configuration(str(path))
    )
    service._online_sensor = publish.HassEntity(
        mqtt=mqtt.client,
        component=publish.HASS_COMPONENT_BINARY_SENSOR,
        node_id="node",
        object_id="online",
        hass_config={},
    )

    service.stop()
    await service._republish_after_reconnect()

    assert publish.HASS_STATE_CONNECTED not in [m.payload for m in mqtt.published]


async def test_reconnect_republishes_configurations_and_online_state(
    tmp_path: Path,
) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG)
    mqtt = FakeMqtt()
    service = probe_app.ProbeService(
        asyncio.get_running_loop(), probe_app.load_configuration(str(path))
    )
    service._online_sensor = publish.HassEntity(
        mqtt=mqtt.client,
        component=publish.HASS_COMPONENT_BINARY_SENSOR,
        node_id="node",
        object_id="online",
        hass_config={},
    )
    republished: list[str] = []

    async def send_probe_configuration() -> None:
        republished.append("probe")

    service._config_senders.append(send_probe_configuration)

    await service._republish_after_reconnect()

    assert republished == ["probe"]
    assert [(m.topic, m.payload, m.qos, m.retain) for m in mqtt.published][1:] == [
        ("homeassistant/binary_sensor/node/online/state", "ON", 1, True)
    ]
    assert mqtt.published[0].topic == "homeassistant/binary_sensor/node/online/config"


async def test_probe_keeps_measuring_while_publishing_hangs(tmp_path: Path) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG)
    service = probe_app.ProbeService(
        asyncio.get_running_loop(), probe_app.load_configuration(str(path))
    )
    mqtt = FakeMqtt(hang=True)
    service._mqtt = mqtt.client
    probe = ScriptedProbe("router", itertools.repeat(10.0), interval=0.1)

    async def no_compound(_probe: object) -> None:
        pass

    run = asyncio.create_task(service._run_probe(probe, no_compound))
    await asyncio.sleep(1)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run

    # A publish may take up to the interval before it is dropped.
    assert probe.state.total_count >= 4


def service_from(tmp_path: Path, text: str) -> probe_app.ProbeService:
    path = tmp_path / "probe.yaml"
    path.write_text(text)
    return probe_app.ProbeService(
        asyncio.get_running_loop(), probe_app.load_configuration(str(path))
    )


async def test_mqtt_client_settings(tmp_path: Path) -> None:
    service = service_from(
        tmp_path,
        "service:\n  id: nas\n"
        "mqtt:\n  host: 127.0.0.1\n  transport: websockets\n"
        "  username: probe\n  password: secret\n" + CONFIG.split("\n", 2)[2],
    )
    service._configure_mqtt("homeassistant/binary_sensor/x/state")

    mqtt = service._mqtt
    assert mqtt.transport == "websockets"
    assert (mqtt.username, mqtt.password) == ("probe", "secret")
    assert mqtt._client_id == b"ha-net-probe_nas"
    assert mqtt.will_topic == "homeassistant/binary_sensor/x/state"
    assert mqtt.will_payload == b"OFF"


async def test_stop_before_run_does_not_connect(tmp_path: Path) -> None:
    service = service_from(tmp_path, CONFIG)

    service.stop()
    await asyncio.wait_for(service.run(), timeout=1)

    assert not service._mqtt.is_connected()


async def test_cancellation_without_stop_is_not_swallowed(tmp_path: Path) -> None:
    service = service_from(tmp_path, CONFIG)

    async def connect_forever() -> None:
        await asyncio.Event().wait()

    service._connect_mqtt = connect_forever  # type: ignore[method-assign]
    run = asyncio.create_task(service.run())
    await asyncio.sleep(0.05)
    run.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run


async def test_compound_probe_is_published_after_its_probes_measure(
    tmp_path: Path,
) -> None:
    service = service_from(tmp_path, CONFIG)
    mqtt = FakeMqtt()
    service._mqtt = mqtt.client
    lost = ScriptedProbe("lost", itertools.repeat(None), interval=0.05)
    answering = ScriptedProbe("answering", itertools.repeat(10.0), interval=0.05)
    service._probes = [lost, answering]
    service._compound_publisher = [
        publish.CompositeAllConnectedPublisher(
            box.Box(name="internet"), [lost, answering], mqtt.client, "node"
        )
    ]

    run = asyncio.create_task(service._run_probes())
    await asyncio.sleep(0.3)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run

    topic = "homeassistant/binary_sensor/node/all_connected_internet"
    published = [m for m in mqtt.published if m.topic.startswith(topic)]
    assert published[0].topic == f"{topic}/config"
    assert published[-1].topic == f"{topic}/state"
    assert published[-1].payload == "ON"
    assert len(published) > 3


async def test_slow_first_configuration_is_still_published(tmp_path: Path) -> None:
    service = service_from(tmp_path, CONFIG)
    mqtt = FakeMqtt(delay=0.3)  # Longer than the probe interval.
    service._mqtt = mqtt.client
    probe = ScriptedProbe("router", itertools.repeat(10.0), interval=0.1)

    async def no_compound(_probe: object) -> None:
        pass

    run = asyncio.create_task(service._run_probe(probe, no_compound))
    await asyncio.sleep(1)
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run

    configs = [m.topic for m in mqtt.published if m.topic.endswith("/config")]
    assert len(configs) == 8
    assert probe.state.total_count >= 4
