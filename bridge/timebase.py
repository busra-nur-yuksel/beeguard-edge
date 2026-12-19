"""Turning device timestamps into trustworthy UTC times (Stage 5A).

The Raspberry Pi has no RTC: until NTP has synchronized, its wall clock may
be days off. Every event carries ``boot_id``, ``mono`` (monotonic seconds,
shared by all processes of one boot), ``wall`` and ``clock_synced``.

Rules (in order):

1. Same boot as the bridge and the clock is synchronized NOW:
   ``utc = now_wall - (now_mono - event_mono)``. Correct even if the event
   was recorded before NTP fixed the clock.
2. The event was recorded with a synchronized clock: its own ``wall``.
3. Otherwise the time is not known yet:
   * same boot -> wait (the event stays pending until NTP syncs);
   * another boot -> it can never be resolved; the caller drops it and
     counts it (a wrong date would be worse than a missing record).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Literal

Resolution = Literal["ok", "pending", "unresolvable"]


@dataclass(frozen=True)
class Stamp:
    boot_id: str
    mono: float
    wall: str | None = None
    clock_synced: bool | None = None


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_wall(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class TimeBase:
    def __init__(
        self,
        boot_id: str,
        *,
        synced: Callable[[], bool | None],
        assume_synced_if_unknown: bool = False,
        mono: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.boot_id = boot_id
        self._synced = synced
        self._assume = assume_synced_if_unknown
        self._mono = mono
        self._wall = wall

    def synced_now(self) -> bool:
        value = self._synced()
        return bool(value) or (value is None and self._assume)

    def resolve(self, stamp: Stamp) -> tuple[Resolution, str | None]:
        if stamp.boot_id == self.boot_id and self.synced_now():
            return "ok", iso(self._wall() - (self._mono() - stamp.mono))
        recorded_synced = stamp.clock_synced is True or (stamp.clock_synced is None and self._assume)
        if recorded_synced:
            ts = parse_wall(stamp.wall)
            if ts is not None:
                return "ok", iso(ts)
        if stamp.boot_id == self.boot_id:
            return "pending", None
        return "unresolvable", None

    def resolve_status(self, status: dict) -> tuple[Resolution, str | None]:  # type: ignore[type-arg]
        """Time of a status snapshot (its own boot_id / mono / wall / clock_synced)."""
        return self.resolve(Stamp(str(status.get("boot_id", "")), float(status.get("mono") or 0.0),
                                  status.get("wall"), status.get("clock_synced")))

    def same_boot_age(self, mono: float, boot_id: str) -> float | None:
        """Seconds since ``mono`` if recorded on this boot (else None)."""
        if boot_id != self.boot_id:
            return None
        return self._mono() - mono
