"""Publishing one Home Assistant entity."""

import logging

import pytest

from hanetprobe import publish

from .conftest import FakeMqtt


def make_entity(mqtt: FakeMqtt) -> publish.HassEntity:
    return publish.HassEntity(
        mqtt=mqtt.client,
        component=publish.HASS_COMPONENT_SENSOR,
        node_id="node",
        object_id="sensor",
        hass_config={},
    )


async def test_failed_configuration_publish_is_logged_not_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mqtt = FakeMqtt(error=RuntimeError("not connected"))

    await make_entity(mqtt).send_configuration()

    assert "not connected" in caplog.text


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


async def test_failing_publish_warns_once_until_it_works_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    mqtt = FakeMqtt(error=RuntimeError("not connected"))
    entity = make_entity(mqtt)

    for _ in range(3):
        await entity.send_state(1)
        await entity.send_configuration()
    assert len(warnings(caplog)) == 1
    assert "not connected" in warnings(caplog)[0]

    caplog.clear()
    mqtt.error = None
    for _ in range(publish.PublishErrorLog.RECOVERED_AFTER):
        await entity.send_state(1)
    assert [r.getMessage() for r in caplog.records if "again" in r.getMessage()] == [
        "Publishing to MQTT works again."
    ]

    caplog.clear()
    mqtt.error = RuntimeError("gone")
    await entity.send_state(1)
    assert len(warnings(caplog)) == 1


async def test_publishing_that_fails_now_and_then_is_not_logged_as_recovered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    mqtt = FakeMqtt()
    entity = make_entity(mqtt)

    for _ in range(10):
        mqtt.error = RuntimeError("slow broker")
        await entity.send_state(1)
        mqtt.error = None
        await entity.send_state(1)

    assert len(warnings(caplog)) == 1
    assert "Publishing to MQTT works again." not in caplog.text
