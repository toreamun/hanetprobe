"""Compound probe state."""

import box
import pytest

from hanetprobe import publish

from .conftest import FakeMqtt, ScriptedProbe


@pytest.mark.parametrize(
    ("rtts_a", "rtts_b", "expected"),
    [
        ([10.0], [12.0], publish.HASS_STATE_CONNECTED),
        ([None], [12.0], publish.HASS_STATE_CONNECTED),
        ([None], [None], publish.HASS_STATE_DISCONNECTED),
        ([10.0, None], [12.0, None], publish.HASS_STATE_DISCONNECTED),
        ([None, 10.0], [None, None], publish.HASS_STATE_CONNECTED),
    ],
)
async def test_disconnected_when_latest_measurement_of_all_probes_lost(
    rtts_a: list[float | None], rtts_b: list[float | None], expected: str
) -> None:
    probes = [ScriptedProbe("a", rtts_a), ScriptedProbe("b", rtts_b)]
    mqtt = FakeMqtt()
    compound = publish.CompositeAllConnectedPublisher(
        box.Box(name="internet"), probes, mqtt.client, "node"
    )

    for _ in rtts_a:
        for probe in probes:
            await probe.probe()

    await compound.send_state()

    assert mqtt.last_payload("/state") == expected


async def test_no_state_until_every_probe_has_measured() -> None:
    lost = ScriptedProbe("lost", [None, None])
    answering = ScriptedProbe("answering", [10.0])
    mqtt = FakeMqtt()
    compound = publish.CompositeAllConnectedPublisher(
        box.Box(name="internet"), [lost, answering], mqtt.client, "node"
    )

    await lost.probe()
    await compound.send_state()
    assert mqtt.published == []

    await answering.probe()
    await compound.send_state()
    await lost.probe()
    await compound.send_state()
    assert [m.payload for m in mqtt.published] == ["ON", "ON"]


def test_compound_probe_without_its_probes_names_itself() -> None:
    config = box.Box(name="internet", probes=[{"type": "dns", "name": "missing"}])

    with pytest.raises(ValueError, match="internet"):
        publish.create_composite_publisher(
            config, [ScriptedProbe("a", [])], "node", FakeMqtt().client
        )
