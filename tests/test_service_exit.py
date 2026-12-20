"""How the service process ends when it cannot run or cannot connect."""

import signal
import socket
from pathlib import Path

from .helpers import MQTT_HOST, Service, write_service_config


def test_exits_with_error_on_configuration_error(tmp_path: Path) -> None:
    config = tmp_path / "probe.yaml"
    config.write_text("probes:\n  dns: []\n")  # mqtt.host is required
    service = Service(config)
    try:
        assert service.wait(timeout=10) == 1, service.output
        assert "Configuration error" in service.output
    finally:
        service.kill()


def test_exits_with_error_when_no_probes_are_configured(tmp_path: Path) -> None:
    service = Service(write_service_config(tmp_path, "noprobes", probes=""))
    try:
        assert service.wait(timeout=10) == 1, service.output
        assert "No probes configured" in service.output
    finally:
        service.kill()


def test_sigterm_while_broker_is_unreachable(tmp_path: Path) -> None:
    with socket.socket() as unused:
        unused.bind((MQTT_HOST, 0))
        closed_port = unused.getsockname()[1]
    service = Service(write_service_config(tmp_path, "unreachable", closed_port))
    try:
        assert service.wait_for_output("Unable to connect", timeout=10), service.output

        service.send_signal(signal.SIGTERM)

        assert service.wait() == 0, service.output
    finally:
        service.kill()


def test_exits_with_error_on_logging_configuration_error(tmp_path: Path) -> None:
    config = write_service_config(tmp_path, "badlogging")
    config.write_text(
        config.read_text()
        + "logging:\n  version: 1\n  root:\n    handlers: [missing]\n"
    )
    service = Service(config)
    try:
        assert service.wait(timeout=10) == 1, service.output
        assert "Logging configuration error" in service.output
    finally:
        service.kill()
