"""What the probes ask dnspython and icmplib to do."""

from types import SimpleNamespace
from typing import Any

import box
import dns.asyncquery
import dns.exception
import dns.message
import icmplib
import pytest

from hanetprobe import dns_probe, ping_probe

CONFIG = {
    "name": "target",
    "target_adr": "192.0.2.1",
    "interval": 0,
    "timeout": 0.7,
    "history_len": 10,
    "query_names": ["example.com"],
    "payload_size": 100,
    "privileged": True,
}


async def test_dns_query_is_sent_to_the_target_with_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, float]] = []

    async def udp(query: dns.message.Message, where: str, **kwargs: Any) -> Any:
        calls.append((where, kwargs["timeout"]))
        reply = dns.message.make_response(query)
        reply.time = 0.02
        return reply

    monkeypatch.setattr(dns.asyncquery, "udp", udp)
    probe = dns_probe.DnsProbe(box.Box(CONFIG))

    await probe.probe()

    assert calls == [("192.0.2.1", 0.7)]
    assert probe.state.current is not None
    assert probe.state.current.rtt == 20
    assert probe.state.current.bytes_sent > 0
    assert probe.state.current.bytes_received > 0


async def test_dns_timeout_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    async def time_out(*_args: Any, **_kwargs: Any) -> None:
        raise dns.exception.Timeout

    monkeypatch.setattr(dns.asyncquery, "udp", time_out)
    probe = dns_probe.DnsProbe(box.Box(CONFIG))

    await probe.probe()

    assert probe.state.total_lost_count == 1
    assert probe.state.current is not None
    assert probe.state.current.bytes_received == 0


async def test_ping_settings_are_given_to_icmplib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    async def ping(address: str, **kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(packet_loss=0.0, rtts=[4.0], address=address)

    monkeypatch.setattr(icmplib, "async_ping", ping)
    probe = ping_probe.PingProbe(box.Box(CONFIG))

    await probe.probe()

    assert len(calls) == 1
    assert calls[0]["count"] == 1
    assert calls[0]["payload_size"] == 100
    assert calls[0]["privileged"] is True
    assert 0.6 < calls[0]["timeout"] <= 0.7
    # The ICMP header adds 8 bytes to the payload.
    assert probe.state.current == (4.0, 108, 108)


async def test_ping_without_reply_times_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unreachable(address: str, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(packet_loss=0.0, rtts=[], address=address)

    monkeypatch.setattr(icmplib, "async_ping", unreachable)
    probe = ping_probe.PingProbe(box.Box(CONFIG))

    await probe.probe()

    assert probe.state.current == (None, 108, 0)
