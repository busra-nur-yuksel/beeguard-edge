"""Pan-tilt servo control on a PCA9685 (MG996R servos).

Frames:
* *physical* angle: the angle sent to the servo driver (0..actuation range).
  Mechanical limits (``min_angle_deg``/``max_angle_deg``) are physical.
* *logical* angle: degrees relative to the calibrated center; positive =
  the axis' positive direction. ``inverted`` flips the sign. Higher layers
  (tracking) only use logical angles.

Motion is non-blocking: :meth:`ServoAxis.set_target` stores a clamped
target and :meth:`ServoAxis.update` moves toward it at no more than
``max_speed_dps``.

LIMITATION: hobby servos give no position feedback. At the first command
after power-up the servo jumps from its unknown position to the center at
full speed. The mechanism should rest near center before start, and the
motion area must be clear.
"""

from __future__ import annotations

import logging
import math

from config import ServoAxisConfig
from hardware.interfaces import DEFAULT_CLOCK, Clock, HardwareError, HealthStatus, ServoDriver

log = logging.getLogger(__name__)

MAX_STEP_DT_S = 0.1
"""Cap on the time step used for rate limiting, so a late update() call
cannot turn into one large jump."""


CLAMP_LOG_INTERVAL_S = 5.0


class ServoError(HardwareError):
    """Servo command refused or servo driver failed."""


class ServoAxis:
    def __init__(
        self,
        name: str,
        cfg: ServoAxisConfig,
        driver: ServoDriver,
        *,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self.name = name
        self.cfg = cfg
        self._driver = driver
        self._clock = clock
        self._sign = -1.0 if cfg.inverted else 1.0
        self._opened = False
        self._homed = False
        self._current: float | None = None  # physical, last commanded
        self._target: float | None = None  # physical
        self._last_update: float | None = None
        self._fault: str | None = None
        self.clamp_events = 0
        self._last_clamp_log = -math.inf

    # ---- frame conversion -----------------------------------------------

    def clamp_physical(self, angle_deg: float) -> float:
        return min(self.cfg.max_angle_deg, max(self.cfg.min_angle_deg, angle_deg))

    def to_physical(self, logical_deg: float) -> float:
        """Logical -> physical, clamped to the mechanical limits."""
        return self.clamp_physical(self.cfg.center_angle_deg + self._sign * logical_deg)

    def to_logical(self, physical_deg: float) -> float:
        return self._sign * (physical_deg - self.cfg.center_angle_deg)

    @property
    def logical_limits(self) -> tuple[float, float]:
        a = self.to_logical(self.cfg.min_angle_deg)
        b = self.to_logical(self.cfg.max_angle_deg)
        return (min(a, b), max(a, b))

    # ---- lifecycle ------------------------------------------------------

    def open(self) -> None:
        self._call(
            self._driver.configure_channel,
            self.cfg.channel,
            self.cfg.min_pulse_us,
            self.cfg.max_pulse_us,
            self.cfg.actuation_range_deg,
        )
        self._opened = True

    def home(self) -> None:
        """Command the center position directly (position is unknown before)."""
        self._require_open()
        center = self.cfg.center_angle_deg
        log.warning("servo %s: homing to %.1f deg without rate limit (unknown start)", self.name, center)
        self._write(center)
        self._target = center
        self._homed = True
        self._last_update = self._clock()

    def set_target(self, logical_deg: float) -> float:
        """Set a new target (logical degrees). Returns the clamped physical target.

        Targets within ``deadband_deg`` of the current target are ignored.
        """
        self._require_ready()
        if not math.isfinite(logical_deg):
            raise ServoError(f"servo {self.name}: non-finite target")
        raw = self.cfg.center_angle_deg + self._sign * logical_deg
        physical = self.clamp_physical(raw)
        if physical != raw:
            self.clamp_events += 1
            now = self._clock()
            if now - self._last_clamp_log >= CLAMP_LOG_INTERVAL_S:  # D1: no 10 Hz log spam
                self._last_clamp_log = now
                log.warning(
                    "servo %s: target %.1f clamped to %.1f (limits %.1f..%.1f, %d clamps so far)",
                    self.name, raw, physical, self.cfg.min_angle_deg, self.cfg.max_angle_deg,
                    self.clamp_events,
                )
        assert self._target is not None
        if abs(physical - self._target) >= self.cfg.deadband_deg:
            self._target = physical
        return self._target

    def update(self) -> bool:
        """Advance toward the target with the speed limit. Returns True if moved."""
        self._require_ready()
        assert self._current is not None and self._target is not None
        now = self._clock()
        dt = 0.0 if self._last_update is None else min(max(0.0, now - self._last_update), MAX_STEP_DT_S)
        self._last_update = now
        error = self._target - self._current
        if error == 0.0:
            return False
        max_step = self.cfg.max_speed_dps * dt
        if max_step <= 0.0:
            return False
        step = max(-max_step, min(max_step, error))
        self._write(self.clamp_physical(self._current + step))
        return True

    def shutdown(self, behavior: str) -> None:
        """Apply the shutdown behavior: 'hold' keeps the last pulse, 'release' stops pulses."""
        if not self._opened:
            return
        if behavior == "release":
            self._call(self._driver.release, self.cfg.channel)
            self._homed = False
            self._current = None
            log.info("servo %s released", self.name)
        elif behavior == "hold":
            log.info("servo %s holding last position %s deg", self.name, self._current)
        else:
            raise ServoError(f"unknown shutdown behavior {behavior!r}")
        self._opened = False

    # ---- queries --------------------------------------------------------

    @property
    def is_settled(self) -> bool:
        return self._homed and self._current is not None and self._current == self._target

    @property
    def current_physical(self) -> float | None:
        return self._current

    @property
    def current_logical(self) -> float | None:
        return None if self._current is None else self.to_logical(self._current)

    @property
    def target_physical(self) -> float | None:
        return self._target

    @property
    def fault_reason(self) -> str | None:
        return self._fault

    def health(self) -> HealthStatus:
        details: dict[str, object] = {
            "channel": self.cfg.channel,
            "current_deg": self._current,
            "target_deg": self._target,
            "validated": self.cfg.validated,
        }
        if self._fault:
            return HealthStatus(False, f"fault: {self._fault}", details)
        if not self._opened:
            return HealthStatus(False, "not open", details)
        if not self._homed:
            return HealthStatus(False, "not homed", details)
        return HealthStatus(True, "ok", details)

    # ---- internals ------------------------------------------------------

    def _require_open(self) -> None:
        if self._fault:
            raise ServoError(f"servo {self.name}: in fault ({self._fault})")
        if not self._opened:
            raise ServoError(f"servo {self.name}: not open")

    def _require_ready(self) -> None:
        self._require_open()
        if not self._homed:
            raise ServoError(f"servo {self.name}: not homed")

    def _write(self, physical_deg: float) -> None:
        # Defence in depth: never send anything outside the mechanical limits.
        if not self.cfg.min_angle_deg <= physical_deg <= self.cfg.max_angle_deg:
            raise ServoError(f"servo {self.name}: refused out-of-limit angle {physical_deg}")
        self._call(self._driver.set_angle, self.cfg.channel, physical_deg)
        self._current = physical_deg

    def _call(self, fn, *args) -> None:  # type: ignore[no-untyped-def]
        try:
            fn(*args)
        except HardwareError as exc:
            self._fault = str(exc)
            log.error("servo %s FAULT: %s", self.name, exc)
            raise ServoError(f"servo {self.name}: driver failure: {exc}") from exc


class PanTilt:
    """Two axes moved together. Faults on either axis stop both."""

    def __init__(
        self, pan: ServoAxis, tilt: ServoAxis, driver: ServoDriver, shutdown_behavior: str = "hold"
    ) -> None:
        self.pan = pan
        self.tilt = tilt
        self._driver = driver
        self._shutdown_behavior = shutdown_behavior
        self._closed = False

    @property
    def axes(self) -> tuple[ServoAxis, ServoAxis]:
        return (self.pan, self.tilt)

    def open(self) -> None:
        for axis in self.axes:
            axis.open()

    def home(self) -> None:
        for axis in self.axes:
            axis.home()

    def set_target(self, pan_deg: float, tilt_deg: float) -> tuple[float, float]:
        self._require_no_fault()
        return (self.pan.set_target(pan_deg), self.tilt.set_target(tilt_deg))

    def update(self) -> bool:
        self._require_no_fault()
        moved_pan = self.pan.update()
        moved_tilt = self.tilt.update()
        return moved_pan or moved_tilt

    @property
    def is_settled(self) -> bool:
        return self.pan.is_settled and self.tilt.is_settled

    @property
    def fault_reason(self) -> str | None:
        return self.pan.fault_reason or self.tilt.fault_reason

    def health(self) -> HealthStatus:
        hp, ht = self.pan.health(), self.tilt.health()
        ok = hp.ok and ht.ok
        summary = "ok" if ok else f"pan: {hp.summary}; tilt: {ht.summary}"
        return HealthStatus(ok, summary, {"pan": hp.details, "tilt": ht.details})

    def close(self) -> None:
        """Apply the shutdown behavior on both axes (best effort), then close the driver."""
        if self._closed:
            return
        self._closed = True
        for axis in self.axes:
            try:
                axis.shutdown(self._shutdown_behavior)
            except HardwareError:
                log.exception("servo %s: shutdown failed", axis.name)
        try:
            self._driver.close()
        except Exception:
            log.exception("servo driver close failed")

    def _require_no_fault(self) -> None:
        reason = self.fault_reason
        if reason:
            raise ServoError(f"pan-tilt in fault: {reason}")
