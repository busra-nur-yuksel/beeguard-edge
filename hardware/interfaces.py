"""Hardware contracts shared by real and mock backends.

Low-level backends speak in *electrical* terms (pin level True = HIGH).
Logical meaning (relay ON/OFF, motion yes/no) is decided by the modules
built on top of them, so that e.g. the active-low conversion lives in one
place only (``hardware.relay``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

Clock = Callable[[], float]
"""Monotonic clock in seconds. Inject a fake one in tests."""

DEFAULT_CLOCK: Clock = time.monotonic


class HardwareError(RuntimeError):
    """A hardware backend failed (GPIO, I2C, missing library, ...)."""


@dataclass(frozen=True)
class HealthStatus:
    ok: bool
    summary: str
    details: dict[str, object] = field(default_factory=dict)


class DigitalInput(Protocol):
    def read(self) -> bool:
        """Return the electrical level (True = HIGH)."""
        ...

    def close(self) -> None: ...


class DigitalOutput(Protocol):
    def write(self, level: bool) -> None:
        """Drive the electrical level (True = HIGH)."""
        ...

    def close(self) -> None: ...


class ServoDriver(Protocol):
    """Multi-channel hobby-servo PWM driver (e.g. PCA9685)."""

    def configure_channel(
        self, channel: int, min_pulse_us: int, max_pulse_us: int, actuation_range_deg: float
    ) -> None: ...

    def set_angle(self, channel: int, angle_deg: float) -> None: ...

    def release(self, channel: int) -> None:
        """Stop sending pulses on the channel (servo loses holding torque)."""
        ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class MotionEvent:
    """A (debounced, coalesced) motion detection from one motion source."""

    source: str
    timestamp: float
    coalesced_before: int = 0
    """Retriggers suppressed since the previous emitted event."""


class MotionSource(Protocol):
    """Anything that reports motion events (PIR today; more sensors later)."""

    name: str

    def open(self) -> None: ...

    def poll(self) -> MotionEvent | None: ...

    @property
    def active(self) -> bool: ...

    def health(self) -> HealthStatus: ...

    def close(self) -> None: ...


class PositionAxis(Protocol):
    """One positioning axis (servo today; other motor types later).

    Positions are *logical* degrees relative to the calibrated center;
    positive = the configured positive direction of the axis.
    """

    name: str

    def open(self) -> None: ...

    def home(self) -> None: ...

    def set_target(self, logical_deg: float) -> float: ...

    def update(self) -> bool: ...

    @property
    def is_settled(self) -> bool: ...

    def shutdown(self, behavior: str) -> None: ...

    def health(self) -> HealthStatus: ...
