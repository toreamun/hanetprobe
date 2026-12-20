"""The logging section of the configuration file."""

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from hanetprobe import probe_app

CONFIG = """
mqtt:
  host: 127.0.0.1
probes:
  dns:
    - name: resolver
      target-adr: 192.0.2.53
logging:
  version: 1
  handlers:
    console:
      class: logging.StreamHandler
  root:
    level: INFO
    handlers: [console]
"""

PACKAGE_LOGGERS = [
    "hanetprobe.dns_probe",
    "hanetprobe.ping_probe",
    "hanetprobe.publish",
]


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    for name in PACKAGE_LOGGERS:
        logging.getLogger(name).disabled = False


def test_logging_section_keeps_the_package_loggers(tmp_path: Path) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG)

    probe_app.configure_logging(probe_app.load_configuration(str(path)))

    assert [n for n in PACKAGE_LOGGERS if logging.getLogger(n).disabled] == []


def test_logging_section_can_still_disable_existing_loggers(tmp_path: Path) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG + "  disable_existing_loggers: true\n")

    probe_app.configure_logging(probe_app.load_configuration(str(path)))

    assert all(logging.getLogger(n).disabled for n in PACKAGE_LOGGERS)


def test_log_level_is_set_on_the_root_logger(tmp_path: Path) -> None:
    path = tmp_path / "probe.yaml"
    # Not WARNING, which is the root logger's level to begin with.
    path.write_text("service:\n  log-level: DEBUG\nmqtt:\n  host: 127.0.0.1\n")

    probe_app.configure_logging(probe_app.load_configuration(str(path)))

    assert logging.getLogger().level == logging.DEBUG


def test_logging_section_is_applied(tmp_path: Path) -> None:
    path = tmp_path / "probe.yaml"
    path.write_text(CONFIG.replace("level: INFO", "level: ERROR"))

    probe_app.configure_logging(probe_app.load_configuration(str(path)))

    assert logging.getLogger().level == logging.ERROR
