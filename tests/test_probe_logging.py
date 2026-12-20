"""What the probes log about their measurements."""

import logging
from types import SimpleNamespace
from typing import Any

import box
import dns.exception
import dns.message
import pytest

from hanetprobe import dns_probe, ping_probe

CONFIG = {
    "name": "target",
    "target_adr": "192.0.2.1",
    "interval": 5.0,
    "timeout": 0.5,
    "history_len": 10,
    "query_names": ["example.com"],
    "payload_size": 56,
    "privileged": False,
}


async def test_dns_timeout_logs_the_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def time_out(*_args: Any, **_kwargs: Any) -> None:
        raise dns.exception.Timeout

    monkeypatch.setattr(dns_probe.dns.asyncquery, "udp", time_out)
    probe = dns_probe.DnsProbe(box.Box(CONFIG))

    caplog.set_level(logging.INFO)
    await probe.probe()

    assert "timed out after 0.5 sec" in caplog.text


async def test_ping_timeout_logs_the_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def lost(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(packet_loss=1.0, rtts=[], address="192.0.2.1")

    monkeypatch.setattr(ping_probe.icmplib, "async_ping", lost)
    probe = ping_probe.PingProbe(box.Box(CONFIG))

    caplog.set_level(logging.INFO)
    await probe.probe()

    assert "timed out after 0.5 sec" in caplog.text


async def test_dns_measurement_is_logged_at_debug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def answer(*_args: Any, **_kwargs: Any) -> Any:
        reply = dns.message.make_response(dns.message.make_query("example.com", "A"))
        reply.time = 0.01
        return reply

    monkeypatch.setattr(dns_probe.dns.asyncquery, "udp", answer)
    probe = dns_probe.DnsProbe(box.Box(CONFIG))

    caplog.set_level(logging.DEBUG)
    await probe.probe()

    assert probe.state.current is not None and probe.state.current.rtt == 10
    received = [r for r in caplog.records if "received" in r.getMessage()]
    assert [r.levelno for r in received] == [logging.DEBUG]


async def test_ping_measurement_is_logged_at_debug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def reply(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(packet_loss=0.0, rtts=[3.0], address="192.0.2.1")

    monkeypatch.setattr(ping_probe.icmplib, "async_ping", reply)
    probe = ping_probe.PingProbe(box.Box(CONFIG))

    caplog.set_level(logging.DEBUG)
    await probe.probe()

    received = [r for r in caplog.records if "received" in r.getMessage()]
    assert [r.levelno for r in received] == [logging.DEBUG]
