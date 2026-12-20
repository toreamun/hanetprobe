"""Shared test doubles."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, cast

import asyncio_paho
import box
import pytest

from hanetprobe import common, publish


@dataclass
class Published:
    topic: str
    payload: Any
    qos: int
    retain: bool


@dataclass
class FakeMqtt:
    """Records what is published instead of sending it."""

    published: list[Published] = field(default_factory=list)
    error: Exception | None = None
    hang: bool = False
    delay: float = 0

    async def asyncio_publish(
        self, topic: str, payload: Any = None, qos: int = 0, retain: bool = False
    ) -> None:
        if self.error is not None:
            raise self.error
        if self.hang:
            # As a publish waiting for a broker that does not answer.
            await asyncio.Event().wait()
        await asyncio.sleep(self.delay)
        self.published.append(Published(topic, payload, qos, retain))

    @property
    def client(self) -> asyncio_paho.AsyncioPahoClient:
        """This fake, typed as the client it stands in for."""
        return cast(asyncio_paho.AsyncioPahoClient, self)

    def last_payload(self, topic_end: str) -> Any:
        """Payload of the last message to a topic ending with topic_end."""
        matches = [p for p in self.published if p.topic.endswith(topic_end)]
        assert matches, f"nothing published to *{topic_end}"
        return matches[-1].payload


_EXHAUSTED: Any = object()


class ScriptedProbe(common.ProbeBase):
    """A probe whose round-trip times are given in advance; None is lost."""

    def __init__(
        self,
        name: str,
        rtts: Iterable[float | None],
        history_len: int = 10,
        interval: float = 0,
        timeout: float = 1,
    ) -> None:
        super().__init__(
            logging.getLogger(__name__),
            box.Box(
                name=name,
                interval=interval,
                timeout=timeout,
                history_len=history_len,
                publish_precision=1,
            ),
        )
        self._rtts = iter(rtts)

    @property
    def probe_type(self) -> str:
        return "ping"

    async def _probe_action(self) -> common.ProbeResult:
        # ProbeBase turns an exception into a lost measurement, so a test that
        # probes more often than it scripted would otherwise pass silently.
        rtt = next(self._rtts, _EXHAUSTED)
        if rtt is _EXHAUSTED:
            pytest.fail(f"probe {self.name} has no more scripted round-trip times")
        return common.ProbeResult(rtt, 64, 0 if rtt is None else 64)


@pytest.fixture(autouse=True)
def fresh_publish_error_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with publishing working, as a new service does."""
    monkeypatch.setattr(publish, "publish_errors", publish.PublishErrorLog())
