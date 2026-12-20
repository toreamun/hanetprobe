"""Home Assistant discovery messages must not change.

Home Assistant identifies an entity by its unique_id, and the topics carry the
same names: a change gives users new entities and loses their history,
automations and custom names. tests/golden/discovery.json holds the messages as
published by hanetprobe 0.9.3, the last version before this test; change it only together with a migration.
"""

import json
from pathlib import Path
from typing import Any

import box
import pytest

from hanetprobe import dns_probe, ping_probe, probe_app, publish

from .conftest import FakeMqtt

GOLDEN = Path(__file__).parent / "golden" / "discovery.json"


async def published_discovery() -> dict[str, Any]:
    mqtt = FakeMqtt()
    node_id = "ha-net-probe_nas"
    ping = ping_probe.PingProbe(
        box.Box(
            name="Router 1",
            target_adr="192.0.2.1",
            interval=1.0,
            timeout=1.0,
            history_len=100,
            payload_size=56,
            privileged=False,
            publish_precision=1,
        )
    )
    dns = dns_probe.DnsProbe(
        box.Box(
            name="Google DNS",
            target_adr="8.8.8.8",
            interval=2.0,
            timeout=1.0,
            history_len=100,
            query_names=["example.com"],
            publish_precision=1,
        )
    )

    await probe_app.make_online_sensor(
        mqtt.client, node_id, "Home net"
    ).send_configuration()
    for probe in (ping, dns):
        await publish.ProbePublisher(probe, mqtt.client, node_id).send_configuration()
    await publish.CompositeAllConnectedPublisher(
        box.Box(name="Internet"), [ping, dns], mqtt.client, node_id
    ).send_configuration()

    messages: dict[str, Any] = {}
    for message in mqtt.published:
        assert message.topic not in messages, f"published twice: {message.topic}"
        payload = json.loads(message.payload)
        if "sw_version" in payload.get("device", {}):
            payload["device"]["sw_version"] = "<version>"
        messages[message.topic] = {
            "qos": message.qos,
            "retain": message.retain,
            "payload": payload,
        }
    return messages


async def test_discovery_messages_are_unchanged() -> None:
    # Compared as canonical JSON, so that 3 and 3.0 or true and 1 differ too.
    def canonical(messages: dict[str, Any]) -> str:
        return json.dumps(messages, indent=1, sort_keys=True)

    assert canonical(await published_discovery()) == canonical(
        json.loads(GOLDEN.read_text())
    )


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("Router 1", "router_1"),
        ("Google DNS", "google_dns"),
        ("Bærum ruter", "baerum_ruter"),
        ("ÆØÅ æøå", "aeoa_aeoa"),
        ("a.b-c_d", "a_b_c_d"),
        ("  x  ", "x"),
        ("!!!", "unknown"),
        ("", ""),
    ],
)
def test_slugify(text: str, slug: str) -> None:
    assert publish.slugify(text) == slug
