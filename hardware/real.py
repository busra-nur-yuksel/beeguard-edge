"""Real hardware backends (Raspberry Pi).

Hardware libraries are imported lazily inside constructors, so importing
this module is safe on Windows and never touches GPIO/I2C. Objects are only
created by ``hardware.factory`` when the config explicitly selects real
hardware.
"""

from __future__ import annotations

import logging
from typing import Any

from hardware.interfaces import HardwareError

log = logging.getLogger(__name__)


def make_pin_factory(name: str) -> Any:
    """Return a gpiozero pin factory (None = gpiozero default)."""
    if name == "default":
        return None
    if name == "lgpio":
        try:
            from gpiozero.pins.lgpio import LGPIOFactory
        except ImportError as exc:
            raise HardwareError("gpiozero/lgpio not available (Raspberry Pi only)") from exc
        try:
            return LGPIOFactory()
        except Exception as exc:  # lgpio raises its own error types
            raise HardwareError(f"cannot open lgpio pin factory: {exc}") from exc
    raise HardwareError(f"unknown pin factory {name!r}")


class GpioZeroInput:
    """Digital input via gpiozero. ``read()`` returns the electrical level."""

    def __init__(self, pin: int, pull_down: bool, pin_factory: Any = None) -> None:
        try:
            from gpiozero import DigitalInputDevice
        except ImportError as exc:
            raise HardwareError("gpiozero not available (Raspberry Pi only)") from exc
        try:
            if pull_down:
                self._dev = DigitalInputDevice(pin, pull_up=False, pin_factory=pin_factory)
            else:
                self._dev = DigitalInputDevice(
                    pin, pull_up=None, active_state=True, pin_factory=pin_factory
                )
        except Exception as exc:
            raise HardwareError(f"cannot claim GPIO{pin} as input: {exc}") from exc
        self.pin = pin

    def read(self) -> bool:
        try:
            return bool(self._dev.pin.state)
        except Exception as exc:
            raise HardwareError(f"GPIO{self.pin} read failed: {exc}") from exc

    def close(self) -> None:
        self._dev.close()


class GpioZeroOutput:
    """Digital output via gpiozero, driven in electrical terms.

    ``initial_level`` is applied at the moment the pin is claimed. For an
    active-low relay the caller passes True (HIGH = OFF).

    NOTE: when the pin is released (close() or process exit) the kernel may
    return it to INPUT mode. The relay input then depends on the pin's
    pull resistor -- this must be verified physically (`pinctrl get 17,22`
    after the process exits).
    """

    def __init__(self, pin: int, initial_level: bool, pin_factory: Any = None) -> None:
        try:
            from gpiozero import DigitalOutputDevice
        except ImportError as exc:
            raise HardwareError("gpiozero not available (Raspberry Pi only)") from exc
        try:
            # active_high=True: on() == HIGH, so we work in electrical levels.
            self._dev = DigitalOutputDevice(
                pin, active_high=True, initial_value=initial_level, pin_factory=pin_factory
            )
        except Exception as exc:
            raise HardwareError(f"cannot claim GPIO{pin} as output: {exc}") from exc
        self.pin = pin

    def write(self, level: bool) -> None:
        try:
            if level:
                self._dev.on()
            else:
                self._dev.off()
        except Exception as exc:
            raise HardwareError(f"GPIO{self.pin} write failed: {exc}") from exc

    def close(self) -> None:
        self._dev.close()


class Pca9685ServoDriver:
    """PCA9685 via adafruit-circuitpython-servokit."""

    def __init__(self, address: int, frequency_hz: int, i2c_bus: int = 1) -> None:
        if i2c_bus != 1:
            raise HardwareError("only I2C bus 1 is supported by this backend")
        try:
            from adafruit_servokit import ServoKit
        except ImportError as exc:
            raise HardwareError("adafruit-circuitpython-servokit not available") from exc
        self._i2c: Any = None
        try:
            try:  # own the bus object so it can be released on close()
                import board
                import busio

                self._i2c = busio.I2C(board.SCL, board.SDA)
            except ImportError:
                self._i2c = None  # ServoKit creates its own bus
            kwargs: dict[str, Any] = {"i2c": self._i2c} if self._i2c is not None else {}
            self._kit = ServoKit(channels=16, address=address, frequency=frequency_hz, **kwargs)
        except Exception as exc:  # Blinka/I2C raise several types (O1)
            self._release_bus()
            raise HardwareError(f"PCA9685 not reachable at 0x{address:02x}: {exc}") from exc
        self.address = address

    def configure_channel(
        self, channel: int, min_pulse_us: int, max_pulse_us: int, actuation_range_deg: float
    ) -> None:
        try:
            servo = self._kit.servo[channel]
            servo.set_pulse_width_range(min_pulse_us, max_pulse_us)
            servo.actuation_range = actuation_range_deg
        except Exception as exc:  # wrap everything so the servo fault is always latched
            raise HardwareError(f"PCA9685 channel {channel} configure failed: {exc}") from exc

    def set_angle(self, channel: int, angle_deg: float) -> None:
        try:
            self._kit.servo[channel].angle = angle_deg
        except Exception as exc:  # wrap everything so the servo fault is always latched
            raise HardwareError(f"PCA9685 channel {channel} write failed: {exc}") from exc

    def release(self, channel: int) -> None:
        try:
            self._kit.servo[channel].angle = None  # duty 0: no pulses
        except Exception as exc:  # wrap everything so the servo fault is always latched
            raise HardwareError(f"PCA9685 channel {channel} release failed: {exc}") from exc

    def close(self) -> None:
        # Deliberately NOT calling PCA9685.deinit(): it resets the chip and
        # would drop every channel (servos lose torque). Hold/release is
        # decided explicitly by the shutdown behavior before close(). Only the
        # I2C bus handle is released (the chip keeps its PWM outputs).
        self._kit = None  # type: ignore[assignment]
        self._release_bus()

    def _release_bus(self) -> None:
        if self._i2c is not None:
            try:
                self._i2c.deinit()
            except Exception:
                log.exception("I2C bus release failed")
            self._i2c = None
