"""PIR motion sensor (HC-SR505) as a polled, debounced motion source.

A PIR event is only a *wake-up hint* for the vision pipeline. It must never
trigger the projector or siren by itself (enforced by the controller).

Polling (instead of GPIO callbacks) keeps the logic deterministic and easy
to test with a fake clock. The HC-SR505 holds its output HIGH for ~8 s, so a
poll period of tens of milliseconds cannot miss a detection.
"""

from __future__ import annotations

import logging

from hardware.interfaces import (
    DEFAULT_CLOCK,
    Clock,
    DigitalInput,
    HardwareError,
    HealthStatus,
    MotionEvent,
)

log = logging.getLogger(__name__)


class PirSensor:
    def __init__(
        self,
        name: str,
        pin_input: DigitalInput,
        *,
        debounce_s: float = 0.05,
        min_event_interval_s: float = 10.0,
        warmup_s: float = 0.0,
        stuck_active_warn_s: float = 120.0,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self.name = name
        self._input = pin_input
        self._debounce_s = debounce_s
        self._min_event_interval_s = min_event_interval_s
        self._warmup_s = warmup_s
        self._stuck_warn_s = stuck_active_warn_s
        self._clock = clock

        self._opened = False
        self._stable = False
        self._stable_since = 0.0
        self._candidate = False
        self._candidate_since = 0.0
        self._warmup_until = 0.0
        self._last_event_at: float | None = None
        self._coalesced = 0
        self._event_count = 0
        self._last_error: str | None = None

    def open(self) -> None:
        now = self._clock()
        level = self._read()
        # Conservative start: an already-HIGH output is treated as state, not
        # as a new detection. A fresh rising edge is required for an event.
        self._stable = self._candidate = level
        self._stable_since = self._candidate_since = now
        self._warmup_until = now + self._warmup_s
        self._opened = True
        log.info("PIR %s opened (initial level %s)", self.name, "HIGH" if level else "LOW")

    def _read(self) -> bool:
        try:
            level = self._input.read()
        except HardwareError as exc:
            self._last_error = str(exc)
            raise
        self._last_error = None
        return level

    def poll(self) -> MotionEvent | None:
        """Sample the input once; return an event on a qualifying rising edge."""
        if not self._opened:
            raise HardwareError(f"PIR {self.name} not opened")
        now = self._clock()
        raw = self._read()

        if raw != self._candidate:
            self._candidate = raw
            self._candidate_since = now
        if raw == self._stable or now - self._candidate_since < self._debounce_s:
            return None

        self._stable = raw
        self._stable_since = now
        if not raw:
            return None
        return self._on_rising_edge(now)

    def _on_rising_edge(self, now: float) -> MotionEvent | None:
        if now < self._warmup_until:
            log.debug("PIR %s edge ignored during warm-up", self.name)
            return None
        if (
            self._last_event_at is not None
            and now - self._last_event_at < self._min_event_interval_s
        ):
            self._coalesced += 1
            return None
        event = MotionEvent(source=self.name, timestamp=now, coalesced_before=self._coalesced)
        self._last_event_at = now
        self._coalesced = 0
        self._event_count += 1
        return event

    @property
    def active(self) -> bool:
        """Debounced output level (True = motion currently reported)."""
        return self._stable

    @property
    def event_count(self) -> int:
        return self._event_count

    def health(self) -> HealthStatus:
        if not self._opened:
            return HealthStatus(False, "not opened")
        if self._last_error:
            return HealthStatus(False, "read error", {"error": self._last_error})
        now = self._clock()
        if self._stable and now - self._stable_since > self._stuck_warn_s:
            return HealthStatus(
                False,
                "output HIGH for too long (stuck sensor or continuous motion)",
                {"active_for_s": round(now - self._stable_since, 1)},
            )
        return HealthStatus(True, "ok", {"active": self._stable, "events": self._event_count})

    def close(self) -> None:
        self._opened = False
        self._input.close()
