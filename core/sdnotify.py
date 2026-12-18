"""Minimal systemd notify client (no dependency): READY, WATCHDOG, STATUS, STOPPING.

Used with ``Type=notify`` + ``WatchdogSec=`` (deploy/systemd/beeguard.service).
The control loop pings ``WATCHDOG=1`` only after a tick has completed, so a
hung loop stops the pings; systemd then kills the process and runs
``ExecStopPost`` (relays OFF via pinctrl, outside Python).

Without ``NOTIFY_SOCKET`` (Windows, manual runs) every call is a no-op.
"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Callable, Mapping

from hardware.interfaces import DEFAULT_CLOCK, Clock

log = logging.getLogger(__name__)

Sender = Callable[[str], None]


def _unix_sender(address: str) -> Sender:
    addr = "\0" + address[1:] if address.startswith("@") else address  # abstract namespace

    def send(message: str) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:  # type: ignore[attr-defined]
            sock.sendto(message.encode(), addr)

    return send


class SystemdNotifier:
    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        sender: Sender | None = None,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        env = os.environ if env is None else env
        address = env.get("NOTIFY_SOCKET", "")
        self._send: Sender | None = sender if sender is not None else (
            _unix_sender(address) if address else None)
        usec = env.get("WATCHDOG_USEC", "")
        self.watchdog_interval_s: float | None = int(usec) / 1e6 if usec.isdigit() else None
        self._clock = clock
        self._last_ping = -1e18
        self.sent: int = 0

    @property
    def enabled(self) -> bool:
        return self._send is not None

    def _notify(self, message: str) -> None:
        if self._send is None:
            return
        try:
            self._send(message)
            self.sent += 1
        except OSError:
            log.exception("sd_notify failed")

    def ready(self) -> None:
        self._notify("READY=1")

    def stopping(self) -> None:
        self._notify("STOPPING=1")

    def status(self, text: str) -> None:
        self._notify(f"STATUS={text}")

    def watchdog(self) -> None:
        """Ping the systemd watchdog, at most 3x per watchdog interval."""
        if self._send is None:
            return
        now = self._clock()
        min_gap = (self.watchdog_interval_s or 3.0) / 3.0
        if now - self._last_ping >= min_gap:
            self._last_ping = now
            self._notify("WATCHDOG=1")
