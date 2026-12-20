"""Publishing one Home Assistant entity."""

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
