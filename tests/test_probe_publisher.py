"""Probe sensor states published to Home Assistant."""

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
