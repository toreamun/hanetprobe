"""Configuration loading and access to its values."""

import platform
from pathlib import Path

import pytest
from box import BoxError

from hanetprobe import probe_app

CONFIG = """
service:
  id: test
mqtt:
  host: 127.0.0.1
probes:
  dns:
    - name: resolver
      target-adr: 192.0.2.53
  ping:
    - name: router
      target-adr: 192.0.2.1
      history-len: 10
compound:
  all-down:
    - name: internet
      probes:
        - type: dns
          name: resolver
        - type: ping
          name: router
"""


@pytest.fixture
def config_file(tmp_path: Path) -> str:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG)
    return str(path)


def test_dashed_keys_are_attributes(config_file: str) -> None:
    config = probe_app.load_configuration(config_file)

    assert config.probes.dns[0].target_adr == "192.0.2.53"
    assert config.probes.ping[0].history_len == 10
    compound = config.compound.all_down[0]
    assert compound.name == "internet"
    assert [(p.type, p.name) for p in compound.probes] == [
        ("dns", "resolver"),
        ("ping", "router"),
    ]


def test_configuration_is_frozen(config_file: str) -> None:
    config = probe_app.load_configuration(config_file)

    with pytest.raises(BoxError):
        config.service.id = "other"


def write_config(tmp_path: Path, text: str) -> str:
    path = tmp_path / "probe.yaml"
    path.write_text(text)
    return str(path)


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        ("service:\n  log-level: DEBUG\n", "DEBUG"),
        ("service:\n  log-level: WARNING\n", "WARNING"),
        ("", "INFO"),
    ],
)
def test_log_level(tmp_path: Path, service: str, expected: str) -> None:
    config = probe_app.load_configuration(
        write_config(tmp_path, f"{service}mqtt:\n  host: 127.0.0.1\n")
    )

    assert config.service.log_level == expected


PING_CONFIG = """
mqtt:
  host: 127.0.0.1
probes:
  ping:
    - name: router
      target-adr: 192.0.2.1
"""


@pytest.mark.parametrize(
    ("setting", "expected", "deprecated"),
    [
        ("", 56, False),
        ("      payload-size: 100\n", 100, False),
        ("      payload_size: 120\n", 120, True),
        ("      payload-size: 100\n      payload_size: 120\n", 100, True),
    ],
)
def test_ping_payload_size(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    setting: str,
    expected: int,
    deprecated: bool,
) -> None:
    config = probe_app.load_configuration(write_config(tmp_path, PING_CONFIG + setting))

    assert config.probes.ping[0].payload_size == expected
    assert ("payload_size is deprecated" in caplog.text) == deprecated


@pytest.mark.parametrize(
    ("hostname", "service", "warned"),
    [
        ("3f2a9c1b7d4e", "", True),
        ("3f2a9c1b7d4e", "service:\n  id: home\n", False),
        ("nas", "", False),
        ("3f2a9c1b7d4e-web", "", False),
    ],
)
def test_warns_when_service_id_is_a_container_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    hostname: str,
    service: str,
    warned: bool,
) -> None:
    monkeypatch.setattr(platform, "node", lambda: hostname)

    config = probe_app.load_configuration(
        write_config(tmp_path, f"{service}mqtt:\n  host: 127.0.0.1\n")
    )

    assert config.service.id == ("home" if service else hostname)
    assert ("service.id is not set" in caplog.text) == warned
