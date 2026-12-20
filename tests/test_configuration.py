"""Configuration loading and access to its values."""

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
