"""Helpers for tests that run the service in a subprocess or use the broker."""

from __future__ import annotations

import contextlib
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest
from paho.mqtt.enums import CallbackAPIVersion

# The test broker from tests/mosquitto/compose.yaml.
MQTT_HOST = "127.0.0.1"
MQTT_PORT = 18840

ONLINE_STATE = "/ha_net_probe/state"

DNS_PROBE = (
    "probes:\n  dns:\n    - name: local\n      target-adr: 127.0.0.1\n"
    "      interval: 0.5\n      timeout: 0.2\n"
)


def write_service_config(
    tmp_path: Path, service_id: str, port: int = MQTT_PORT, probes: str = DNS_PROBE
) -> Path:
    config = tmp_path / "probe.yaml"
    config.write_text(
        f"service:\n  id: {service_id}\n  log-level: DEBUG\n"
        f"mqtt:\n  host: {MQTT_HOST}\n  port: {port}\n{probes}"
    )
    return config


class Subscriber:
    """Collects (topic, payload, retain) from the broker on a background thread."""

    def __init__(self, topic: str) -> None:
        self.messages: queue.Queue[tuple[str, str, bool]] = queue.Queue()
        self._client = mqtt.Client(CallbackAPIVersion.VERSION2)
        self._client.on_connect = lambda c, *_: c.subscribe(topic)
        self._client.on_message = lambda _c, _u, m: self.messages.put(
            (m.topic, m.payload.decode(), m.retain)
        )
        self._client.connect(MQTT_HOST, MQTT_PORT)
        self._client.loop_start()

    def wait_for(self, topic_end: str, payload: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                topic, value, _ = self.messages.get(timeout=remaining)
                if topic.endswith(topic_end) and value == payload:
                    return True
        except queue.Empty:
            pass
        return False

    def clear(self, topic: str) -> None:
        """Remove the retained message on a topic."""
        self._client.publish(topic, b"", retain=True).wait_for_publish(2)

    def close(self) -> None:
        self._client.disconnect()
        self._client.loop_stop()
        # Paho closes the socket pair loop_start() made only when the client is
        # deleted. Without the callbacks, which refer to this subscriber, and
        # without this subscriber's reference, which a test's traceback may keep,
        # the client is deleted at once rather than by the cycle collector. That
        # may finalize the sockets first and warn that they were left open.
        self._client.on_connect = None
        self._client.on_message = None
        del self._client


def retained_state(service_id: str) -> str | None:
    """The retained online state, as a client connecting now would see it."""
    subscriber = Subscriber(
        f"homeassistant/binary_sensor/ha_net_probe_{service_id}{ONLINE_STATE}"
    )
    try:
        _, value, retain = subscriber.messages.get(timeout=2)
        return value if retain else None
    except queue.Empty:
        return None
    finally:
        subscriber.close()


class Service:
    """The service in a subprocess, its output read on a background thread."""

    def __init__(self, config: Path) -> None:
        self._process = subprocess.Popen(
            [sys.executable, "-m", "hanetprobe", str(config)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._lines: queue.Queue[str] = queue.Queue()
        self._output: list[str] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(line)

    @property
    def output(self) -> str:
        while not self._lines.empty():
            self._output.append(self._lines.get())
        return "".join(self._output)

    def wait_for_output(self, text: str, timeout: float) -> bool:
        if text in self.output:
            return True
        deadline = time.monotonic() + timeout
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                line = self._lines.get(timeout=remaining)
                self._output.append(line)
                if text in line:
                    return True
        except queue.Empty:
            pass
        return False

    def send_signal(self, sig: signal.Signals) -> None:
        self._process.send_signal(sig)

    @property
    def running(self) -> bool:
        return self._process.poll() is None

    def wait(self, timeout: float = 15) -> int:
        """Wait for the process to end and return its exit code."""
        try:
            returncode = self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            pytest.fail(f"still running after {timeout} s:\n{self.output}")
        self._close()
        return returncode

    def kill(self) -> None:
        if self.running:
            self._process.kill()
            self._process.wait()
        self._close()

    def _close(self) -> None:
        self._reader.join(timeout=2)
        if self._process.stdout is not None:
            self._process.stdout.close()


class CuttableProxy:
    """A TCP proxy to the test broker whose connections can be cut."""

    def __init__(self) -> None:
        self._server = socket.create_server((MQTT_HOST, 0))
        self.port: int = self._server.getsockname()[1]
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self._acceptor = threading.Thread(target=self._accept, daemon=True)
        self._acceptor.start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            try:
                broker = socket.create_connection((MQTT_HOST, MQTT_PORT))
            except OSError:
                client.close()
                continue
            with self._lock:
                self._sockets += [client, broker]
            for source, target in ((client, broker), (broker, client)):
                threading.Thread(
                    target=self._pipe, args=(source, target), daemon=True
                ).start()

    @staticmethod
    def _pipe(source: socket.socket, target: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                target.sendall(data)
        except OSError:
            pass
        finally:
            target.close()

    def cut(self) -> None:
        """Abort every connection, as when the network fails."""
        with self._lock:
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def close(self) -> None:
        # Closing alone does not wake a thread blocked in accept().
        with contextlib.suppress(OSError):
            self._server.shutdown(socket.SHUT_RDWR)
        self._server.close()
        self._acceptor.join(timeout=2)
        self.cut()
