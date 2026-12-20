"""Configuration values the service cannot run with are configuration errors."""

from pathlib import Path

import confuse
import pytest

from hanetprobe import probe_app

BASE = "mqtt:\n  host: 127.0.0.1\n"


def load(tmp_path: Path, text: str) -> object:
    path = tmp_path / "probe.yaml"
    path.write_text(BASE + text)
    return probe_app.load_configuration(str(path))


def dns_probe(setting: str = "", name: str = "resolver") -> str:
    return f"    - name: {name}\n      target-adr: 192.0.2.53\n{setting}"


def ping_probe(setting: str = "", name: str = "router") -> str:
    return f"    - name: {name}\n      target-adr: 192.0.2.1\n{setting}"


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("      history-len: 0\n", "history-len"),
        ("      history-len: -5\n", "history-len"),
        ("      interval: 0\n", "interval"),
        ("      interval: -1\n", "interval"),
        ("      interval: .inf\n", "interval"),
        ("      interval: .nan\n", "interval"),
        ("      timeout: 0\n", "timeout"),
        ("      timeout: .inf\n", "timeout"),
        ("      query-names: []\n", "query-names"),
    ],
)
def test_invalid_dns_probe_setting(tmp_path: Path, setting: str, message: str) -> None:
    with pytest.raises(confuse.ConfigError, match=message):
        load(tmp_path, "probes:\n  dns:\n" + dns_probe(setting))


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("      history-len: 0\n", "history-len"),
        ("      interval: 0\n", "interval"),
        ("      timeout: -1\n", "timeout"),
        ("      payload-size: -1\n", "payload-size"),
    ],
)
def test_invalid_ping_probe_setting(tmp_path: Path, setting: str, message: str) -> None:
    with pytest.raises(confuse.ConfigError, match=message):
        load(tmp_path, "probes:\n  ping:\n" + ping_probe(setting))


def test_valid_probe_settings(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        "probes:\n  dns:\n"
        + dns_probe("      history-len: 1\n      interval: 0.1\n      timeout: 0.1\n")
        + "  ping:\n"
        + ping_probe("      payload-size: 0\n"),
    )

    assert config.probes.dns[0].history_len == 1  # type: ignore[attr-defined]


def test_compound_probe_without_probes(tmp_path: Path) -> None:
    with pytest.raises(confuse.ConfigError, match="internet"):
        load(
            tmp_path,
            "probes:\n  dns:\n"
            + dns_probe()
            + "compound:\n  all-down:\n    - name: internet\n      probes: []\n",
        )


@pytest.mark.parametrize(
    "probes",
    [
        # Names that differ, but give the same Home Assistant ids.
        "  ping:\n" + ping_probe(name="Router 1") + ping_probe(name="router-1"),
        # A probe's sensor id that equals another probe's sensor id:
        # "dns a" + "average rtt" and "dns a average" + "rtt".
        "  dns:\n" + dns_probe(name="a") + dns_probe(name="a average"),
    ],
)
def test_names_that_give_the_same_entity_ids(tmp_path: Path, probes: str) -> None:
    with pytest.raises(confuse.ConfigError, match="same Home Assistant"):
        load(tmp_path, "probes:\n" + probes)


def test_compound_probe_names_that_give_the_same_entity_id(tmp_path: Path) -> None:
    compound = (
        "    - name: {}\n      probes:\n        - type: dns\n          name: resolver\n"
    )
    with pytest.raises(confuse.ConfigError, match="same Home Assistant"):
        load(
            tmp_path,
            "probes:\n  dns:\n"
            + dns_probe()
            + "compound:\n  all-down:\n"
            + compound.format("Internet")
            + compound.format("internet!"),
        )


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("services:\n  id: x\n", "services"),
        (
            "probes:\n  dns:\n" + dns_probe("      intervall: 2\n"),
            "probes.dns[0].intervall",
        ),
        (
            "probes:\n  ping:\n" + ping_probe("      privilegded: true\n"),
            "probes.ping[0].privilegded",
        ),
        (
            "probes:\n  dns:\n" + dns_probe() + "compound:\n  all_down: []\n",
            "compound.all_down",
        ),
    ],
)
def test_unknown_key_is_warned_about(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str, key: str
) -> None:
    load(tmp_path, text)

    assert f"Unknown configuration key {key}" in caplog.text


def test_known_keys_give_no_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    load(
        tmp_path,
        "service:\n  id: x\n  name: Home\n"
        "probes:\n  dns:\n"
        + dns_probe("      query-names: [example.com]\n")
        + "  ping:\n"
        + ping_probe("      payload_size: 10\n      privileged: false\n")
        + "logging:\n  version: 1\n  anything: goes\n",
    )

    assert "Unknown configuration key" not in caplog.text


@pytest.mark.parametrize(
    "text",
    [
        "probes:\n  dns:\n" + dns_probe() + dns_probe(),
        "probes:\n  ping:\n" + ping_probe() + ping_probe(),
    ],
)
def test_duplicate_probe_names(tmp_path: Path, text: str) -> None:
    with pytest.raises(confuse.ConfigError, match="Duplicate"):
        load(tmp_path, text)


@pytest.mark.parametrize("probe_type", ["dns", "ping"])
def test_compound_probe_with_unknown_probe(tmp_path: Path, probe_type: str) -> None:
    # The dns probe is named resolver, the ping probe router.
    with pytest.raises(confuse.ConfigError, match="not found"):
        load(
            tmp_path,
            "probes:\n  dns:\n"
            + dns_probe()
            + "  ping:\n"
            + ping_probe()
            + "compound:\n  all-down:\n    - name: internet\n      probes:\n"
            + f"        - type: {probe_type}\n          name: other\n",
        )


def test_compound_probe_finds_probes_by_type_and_name(tmp_path: Path) -> None:
    # A ping probe named resolver does not exist, only a dns probe.
    with pytest.raises(confuse.ConfigError, match="ping probe resolver"):
        load(
            tmp_path,
            "probes:\n  dns:\n"
            + dns_probe()
            + "compound:\n  all-down:\n    - name: internet\n      probes:\n"
            + "        - type: ping\n          name: resolver\n",
        )
