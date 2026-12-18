"""In-memory backends. Never touch real hardware; safe on any OS."""

from __future__ import annotations

import logging

from hardware.interfaces import HardwareError

log = logging.getLogger(__name__)


class MockDigitalInput:
    def __init__(self, pin: int, level: bool = False) -> None:
        self.pin = pin
        self.level = level
        self.fail_reads = False
        self.closed = False

    def set_level(self, level: bool) -> None:
        self.level = level

    def read(self) -> bool:
        if self.closed:
            raise HardwareError(f"mock input GPIO{self.pin} is closed")
        if self.fail_reads:
            raise HardwareError(f"simulated read failure on GPIO{self.pin}")
        return self.level

    def close(self) -> None:
        self.closed = True


class MockDigitalOutput:
    def __init__(self, pin: int, initial_level: bool) -> None:
        self.pin = pin
        self.level = initial_level
        self.history: list[bool] = [initial_level]
        self.fail_writes = False
        self.closed = False

    def write(self, level: bool) -> None:
        if self.closed:
            raise HardwareError(f"mock output GPIO{self.pin} is closed")
        if self.fail_writes:
            raise HardwareError(f"simulated write failure on GPIO{self.pin}")
        self.level = level
        self.history.append(level)
        log.debug("mock GPIO%d -> %s", self.pin, "HIGH" if level else "LOW")

    def close(self) -> None:
        self.closed = True


class MockServoDriver:
    def __init__(self) -> None:
        self.angles: dict[int, float | None] = {}
        self.channel_config: dict[int, tuple[int, int, float]] = {}
        self.history: list[tuple[int, float | None]] = []
        self.fail_writes = False
        self.closed = False

    def _check(self) -> None:
        if self.closed:
            raise HardwareError("mock servo driver is closed")
        if self.fail_writes:
            raise HardwareError("simulated I2C failure")

    def configure_channel(
        self, channel: int, min_pulse_us: int, max_pulse_us: int, actuation_range_deg: float
    ) -> None:
        self._check()
        self.channel_config[channel] = (min_pulse_us, max_pulse_us, actuation_range_deg)

    def set_angle(self, channel: int, angle_deg: float) -> None:
        self._check()
        if channel not in self.channel_config:
            raise HardwareError(f"mock servo channel {channel} not configured")
        _, _, rng = self.channel_config[channel]
        if not 0.0 <= angle_deg <= rng:
            raise HardwareError(f"angle {angle_deg} outside 0..{rng}")
        self.angles[channel] = angle_deg
        self.history.append((channel, angle_deg))

    def release(self, channel: int) -> None:
        self._check()
        self.angles[channel] = None
        self.history.append((channel, None))

    def close(self) -> None:
        self.closed = True
