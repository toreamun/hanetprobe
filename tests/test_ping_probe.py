"""Ping probe: name lookup (docs/adr/0002-failed-name-lookup-is-lost-measurement.md) and permissions."""

import logging
import socket
import time
from types import SimpleNamespace
from typing import Any

import box
import icmplib  # type: ignore
import pytest

from hanetprobe import ping_probe


def make_probe(target: str, timeout: float = 0.5) -> ping_probe.PingProbe:
    return ping_probe.PingProbe(
        box.Box(
            name="target",
            target_adr=target,
            interval=0,
            timeout=timeout,
            history_len=10,
            payload_size=56,
            privileged=False,
        )
    )


@pytest.fixture
def pinged(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Addresses given to icmplib, which answers every ping after 5 ms."""
    addresses: list[str] = []

    async def ping(address: str, **_kwargs: Any) -> SimpleNamespace:
        addresses.append(address)
        return SimpleNamespace(packet_loss=0.0, rtts=[5.0], address=address)

    monkeypatch.setattr(ping_probe.icmplib, "async_ping", ping)
    return addresses


def resolve_to(monkeypatch: pytest.MonkeyPatch, address: str | None) -> None:
    def getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        if address is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_RAW, 0, "", (address, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


async def test_name_is_resolved_before_ping(
    monkeypatch: pytest.MonkeyPatch, pinged: list[str]
) -> None:
    resolve_to(monkeypatch, "192.0.2.7")
    probe = make_probe("router.lan.")

    await probe.probe()

    assert pinged == ["192.0.2.7"]
    assert probe.state.current is not None
    assert probe.state.current.rtt == 5.0


async def test_failed_name_lookup_is_lost_measurement(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pinged: list[str],
) -> None:
    resolve_to(monkeypatch, None)
    probe = make_probe("router.lan.")
    caplog.set_level(logging.INFO)

    await probe.probe()

    assert pinged == []
    assert probe.state.current is not None
    assert probe.state.current.rtt is None
    assert probe.state.total_lost_count == 1
    assert "could not resolve router.lan." in caplog.text
    assert "timed out" not in caplog.text


async def test_address_is_pinged_as_given(pinged: list[str]) -> None:
    probe = make_probe("192.0.2.1")

    await probe.probe()

    assert pinged == ["192.0.2.1"]


@pytest.mark.parametrize("privileged", [False, True])
async def test_missing_permission_is_logged_once_and_counted_as_lost(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    privileged: bool,
) -> None:
    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise icmplib.SocketPermissionError(privileged)

    monkeypatch.setattr(ping_probe.icmplib, "async_ping", refuse)
    probe = make_probe("192.0.2.1")

    for _ in range(3):
        await probe.probe()

    assert probe.state.total_lost_count == 3
    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.levelno for r in problems] == [logging.ERROR]
    assert "privileged" in problems[0].getMessage()


def slow_lookup(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    def getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        time.sleep(seconds)  # As a resolver that is slow to answer.
        return [(socket.AF_INET, socket.SOCK_RAW, 0, "", ("192.0.2.7", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


async def test_lookup_that_takes_longer_than_the_timeout_is_lost(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pinged: list[str],
) -> None:
    slow_lookup(monkeypatch, 1.0)
    probe = make_probe("router.lan.", timeout=0.2)
    caplog.set_level(logging.INFO)

    started = time.monotonic()
    await probe.probe()

    assert time.monotonic() - started < 0.6
    assert pinged == []
    assert probe.state.total_lost_count == 1
    assert "could not resolve router.lan." in caplog.text


async def test_ping_gets_the_time_left_after_the_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[float] = []

    async def ping(address: str, **kwargs: Any) -> SimpleNamespace:
        timeouts.append(kwargs["timeout"])
        return SimpleNamespace(packet_loss=0.0, rtts=[5.0], address=address)

    monkeypatch.setattr(ping_probe.icmplib, "async_ping", ping)
    slow_lookup(monkeypatch, 0.2)
    probe = make_probe("router.lan.", timeout=0.5)

    await probe.probe()

    assert len(timeouts) == 1
    assert 0.2 <= timeouts[0] <= 0.31
