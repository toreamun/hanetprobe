"""A probe's history and the statistics published from it."""

import pytest

from hanetprobe import publish

from .conftest import FakeMqtt, ScriptedProbe


async def measured(
    rtts: list[float | None], history_len: int = 10, precision: int = 1
) -> ScriptedProbe:
    probe = ScriptedProbe("router", rtts, history_len=history_len)
    probe.probe_config.publish_precision = precision
    for _ in rtts:
        await probe.probe()
    return probe


async def test_history_keeps_the_latest_in_order() -> None:
    probe = await measured([1.0, 2.0, 3.0, 4.0, 5.0], history_len=3)

    assert probe.history == [3.0, 4.0, 5.0]
    assert probe.state.total_count == 5


async def test_jitter_follows_the_order_of_measurements_across_wrap() -> None:
    # The ring buffer holds [4, 2, 3] after the wrap; in order it is 2, 3, 4.
    probe = await measured([1.0, 2.0, 3.0, 4.0], history_len=3)

    assert probe.get_jitter() == 1.0


async def test_average_and_loss_ignore_and_count_lost_measurements() -> None:
    probe = await measured([10.0, None, 20.0, None])

    assert probe.get_average() == 15.0
    assert probe.get_loss_percent() == 50.0
    assert probe.state.total_lost_count == 2


async def test_bytes_are_counted_per_direction() -> None:
    probe = await measured([10.0, None, 20.0])

    # ScriptedProbe sends 64 bytes each time and receives 64 unless lost.
    assert probe.state.bytes_sent == 192
    assert probe.state.bytes_received == 128


async def test_exception_in_a_measurement_is_a_lost_measurement() -> None:
    probe = ScriptedProbe("router", [])

    async def fail() -> None:
        raise OSError("network is unreachable")

    probe._probe_action = fail  # type: ignore[method-assign,assignment]
    await probe.probe()

    assert probe.state.total_lost_count == 1
    assert probe.state.current is not None
    assert probe.state.current.rtt is None


async def published(probe: ScriptedProbe) -> FakeMqtt:
    mqtt = FakeMqtt()
    await publish.ProbePublisher(probe, mqtt.client, "node").send_state()
    return mqtt


STATISTICS = ["average_rtt", "average_loss", "jitter", "jitter_grade"]


@pytest.mark.parametrize(("count", "published_statistics"), [(3, False), (4, True)])
async def test_statistics_need_40_percent_of_the_history(
    count: int, published_statistics: bool
) -> None:
    mqtt = await published(await measured([10.0] * count))

    topics = [m.topic for m in mqtt.published]
    for sensor in STATISTICS:
        assert any(t.endswith(f"_{sensor}/state") for t in topics) is (
            published_statistics
        )


async def test_published_statistics() -> None:
    mqtt = await published(await measured([10.0, 20.0, 10.0, None]))

    assert mqtt.last_payload("_average_rtt/state") == 13.3
    assert mqtt.last_payload("_average_loss/state") == 25
    assert mqtt.last_payload("_jitter/state") == 10
    # Jitter as a percentage of the average round-trip time.
    assert mqtt.last_payload("_jitter_grade/state") == 75
    assert mqtt.last_payload("_bytes_sent/state") == 256
    assert mqtt.last_payload("_bytes_received/state") == 192


async def test_precision_zero_publishes_whole_numbers() -> None:
    mqtt = await published(await measured([10.4, 10.4, 10.4, 10.4], precision=0))

    assert mqtt.last_payload("_router_rtt/state") == 10
    assert isinstance(mqtt.last_payload("_router_rtt/state"), int)


@pytest.mark.parametrize(("rtt", "state"), [(10.0, "ON"), (None, "OFF")])
async def test_connectivity_follows_the_latest_measurement(
    rtt: float | None, state: str
) -> None:
    mqtt = await published(await measured([10.0, rtt]))

    assert mqtt.last_payload("_connectivity/state") == state
