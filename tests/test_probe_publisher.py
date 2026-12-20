"""Probe sensor states published to Home Assistant."""

import asyncio
import json

import box
import pytest

from hanetprobe import publish

from .conftest import FakeMqtt, ScriptedProbe


async def publish_after(rtts: list[float | None]) -> FakeMqtt:
    probe = ScriptedProbe("router", rtts)
    mqtt = FakeMqtt()
    publisher = publish.ProbePublisher(probe, mqtt.client, "node")
    for _ in rtts:
        await probe.probe()
    await publisher.send_state()
    return mqtt


@pytest.mark.parametrize("sensor", ["average_rtt", "jitter", "jitter_grade"])
async def test_numeric_sensor_without_value_is_unknown(sensor: str) -> None:
    mqtt = await publish_after([None] * 5)

    assert mqtt.last_payload(f"_{sensor}/state") == "None"


async def test_numeric_sensors_with_values() -> None:
    mqtt = await publish_after([10.0, 14.0, 10.0, 14.0, 10.0])

    assert mqtt.last_payload("_router_rtt/state") == 10
    assert mqtt.last_payload("_average_rtt/state") == 11.6
    assert mqtt.last_payload("_average_loss/state") == 0
    assert mqtt.last_payload("_jitter/state") == 4


async def test_lost_measurement_makes_rtt_unknown() -> None:
    mqtt = await publish_after([10.0, None])

    assert mqtt.last_payload("_router_rtt/state") == "None"
    assert mqtt.last_payload("_connectivity/state") == "OFF"


async def test_jitter_grade_of_zero_average_is_unknown() -> None:
    mqtt = await publish_after([0.0] * 5)

    assert mqtt.last_payload("_average_rtt/state") == 0
    assert mqtt.last_payload("_jitter_grade/state") == "None"


@pytest.mark.parametrize(
    ("interval", "timeout", "expire_after"),
    [(1.0, 1.0, 3), (1.0, 0.5, 3), (1.0, 5.0, 7), (10.0, 2.0, 12)],
)
def test_sensors_expire_after_the_longest_measurement_cycle(
    interval: float, timeout: float, expire_after: int
) -> None:
    probe = ScriptedProbe("router", [], interval=interval, timeout=timeout)
    mqtt = FakeMqtt()

    configs = [publish.ProbePublisher(probe, mqtt.client, "node")]
    compound = publish.CompositeAllConnectedPublisher(
        box.Box(name="internet"), [probe], mqtt.client, "node"
    )

    async def configure() -> None:
        await configs[0].send_configuration()
        await compound.send_configuration()

    asyncio.run(configure())
    assert {json.loads(m.payload)["expire_after"] for m in mqtt.published} == {
        expire_after
    }
