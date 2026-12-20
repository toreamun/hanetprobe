"""Ping-probe module."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time

import box
import icmplib  # type: ignore

from . import common

logger = logging.getLogger(__name__)


class PingProbe(common.ProbeBase):
    """Ping probe."""

    def __init__(self, probe_config: box.Box) -> None:
        """Initialize PingProbe."""
        super().__init__(logger, probe_config)
        self._permission_error_logged = False

    @property
    def probe_type(self) -> str:
        """Get probe type."""
        return "ping"

    async def _resolve_target(self) -> str | None:
        """Get the target's address, or None if its name cannot be resolved.

        The name is resolved here, without blocking the event loop, rather than
        by icmplib, which resolves some names with a blocking call. A failed
        lookup, or one that takes longer than the timeout, is a lost
        measurement (docs/adr/0002).
        """
        target = self.probe_config.target_adr
        try:
            ipaddress.ip_address(target)
        except ValueError:
            pass
        else:
            return target
        try:
            async with asyncio.timeout(self.probe_config.timeout):
                infos = await asyncio.get_running_loop().getaddrinfo(
                    target, None, type=socket.SOCK_RAW
                )
        except TimeoutError:
            logger.info(
                "ping-probe %s: could not resolve %s within %.1f sec.",
                self.name,
                target,
                self.probe_config.timeout,
            )
            return None
        except OSError as ex:
            logger.info(
                "ping-probe %s: could not resolve %s: %s", self.name, target, ex
            )
            return None
        return str(infos[0][4][0])

    def _log_permission_error(self, error: Exception) -> None:
        """Explain once that pings cannot be sent; each one counts as lost."""
        if self._permission_error_logged:
            logger.debug("ping-probe %s: %s", self.name, error)
            return
        self._permission_error_logged = True
        if self.probe_config.privileged:
            remedy = "Run the service as root, or set privileged: false."
        else:
            remedy = (
                "Allow the service's group to send pings with the "
                "net.ipv4.ping_group_range sysctl (in Docker, the container's "
                "sysctls option), or set privileged: true and run as root."
            )
        logger.error(
            "ping-probe %s: not allowed to send pings, so every ping is counted "
            "as lost (privileged: %s). %s",
            self.name,
            self.probe_config.privileged,
            remedy,
        )

    async def _probe_action(self) -> common.ProbeResult:
        """Execute probe action."""
        # The lookup and the ping share the timeout.
        started = time.monotonic()
        address = await self._resolve_target()
        if address is None:
            return common.ProbeResult(None, 0, 0)
        timeout = self.probe_config.timeout - (time.monotonic() - started)

        try:
            ping_result = await icmplib.async_ping(
                address,
                count=1,
                timeout=max(timeout, 0.001),
                payload_size=self.probe_config.payload_size,
                privileged=self.probe_config.privileged,
            )
        except icmplib.SocketPermissionError as ex:
            self._log_permission_error(ex)
            return common.ProbeResult(None, 0, 0)

        packet_size = self.probe_config.payload_size + 8

        if ping_result.packet_loss:
            logger.info(
                "ping-probe %s: %s ping timed out after %.1f sec.",
                self.name,
                ping_result.address,
                self.probe_config.timeout,
            )
            return common.ProbeResult(None, packet_size, 0)

        if len(ping_result.rtts) == 0:
            logger.warning(
                "ping-probe %s: the host %s is not reachable.",
                self.name,
                ping_result.address,
            )
            return common.ProbeResult(None, packet_size, 0)

        elapsed_ms = ping_result.rtts[0]

        logger.debug(
            "ping-probe %s: received %d bytes from %s after %.0f ms.",
            self.name,
            packet_size,
            ping_result.address,
            elapsed_ms,
        )

        return common.ProbeResult(elapsed_ms, packet_size, packet_size)
