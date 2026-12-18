"""Builds the hardware layer from config and owns safe open/close ordering.

Backend selection:

==================  ===========  ==================  ==================
system.mode         dry_run      PIR input           relays / servos
==================  ===========  ==================  ==================
mock                any          mock                mock
real                true         real GPIO (read)    mock (never driven)
real                false        real GPIO (read)    real GPIO / PCA9685
==================  ===========  ==================  ==================
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from config import BeeGuardConfig
from hardware.interfaces import DEFAULT_CLOCK, Clock, DigitalInput, DigitalOutput, HealthStatus, ServoDriver
from hardware.light import Projector
from hardware.mock import MockDigitalInput, MockDigitalOutput, MockServoDriver
from hardware.pir import PirSensor
from hardware.relay import RelayBoard
from hardware.servo import PanTilt, ServoAxis
from hardware.siren import Siren

log = logging.getLogger(__name__)


@dataclass
class Hardware:
    pir: PirSensor
    relays: RelayBoard
    projector: Projector
    siren: Siren
    pan_tilt: PanTilt
    actuators_live: bool
    backends: dict[str, str] = field(default_factory=dict)
    pin_factory: Any = None
    """gpiozero pin factory (real GPIO only); closed last."""
    motion_permitted: bool = True
    """False on real servos without ``permissions.servo_motion``: servos are never driven."""
    _opened: bool = False

    def open(self, home_servos: bool = True) -> None:
        """Relays OFF first, then sensors, then servos. Any failure closes everything.

        Servos are only commanded (homed) when ``home_servos`` and motion is
        permitted; otherwise they stay unpowered (no PWM pulses).
        """
        try:
            self.relays.open()
            self.relays.start_watchdog()
            self.pir.open()
            self.pan_tilt.open()
            if home_servos and self.motion_permitted:
                self.pan_tilt.home()
        except BaseException:
            log.exception("hardware open failed: closing safely")
            self.close()
            raise
        self._opened = True

    def health(self) -> dict[str, HealthStatus]:
        pan_tilt = self.pan_tilt.health()
        if not self.motion_permitted and not pan_tilt.ok and not self.pan_tilt.fault_reason:
            # Not homed on purpose: servo motion is not permitted on real hardware.
            pan_tilt = HealthStatus(True, "motion not permitted (servos idle)", pan_tilt.details)
        return {
            "relays": self.relays.health(),
            "pir": self.pir.health(),
            "pan_tilt": pan_tilt,
        }

    def close(self) -> None:
        """Best-effort safe shutdown. Relays OFF first; never raises."""
        for name, step in (
            ("relays", self.relays.close),
            ("pan_tilt", self.pan_tilt.close),
            ("pir", self.pir.close),
        ):
            try:
                step()
            except Exception:
                log.exception("%s close failed", name)
        if self.pin_factory is not None:
            try:
                self.pin_factory.close()
            except Exception:
                log.exception("pin factory close failed")
            self.pin_factory = None
        self._opened = False

    def __enter__(self) -> Hardware:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def build_hardware(cfg: BeeGuardConfig, *, clock: Clock = DEFAULT_CLOCK) -> Hardware:
    """Create backends and components. Real GPIO pins are claimed here."""
    created: list[DigitalInput | DigitalOutput | ServoDriver] = []
    backends: dict[str, str] = {}
    outputs: dict[str, DigitalOutput] = {}
    off_level = RelayBoard.level_for(False, cfg.relay.active_low)
    pin_factory: Any = None
    try:
        if cfg.uses_real_inputs:
            from hardware import real

            pin_factory = real.make_pin_factory(cfg.system.gpio_pin_factory)
            pir_input: DigitalInput = real.GpioZeroInput(cfg.pir.pin, cfg.pir.pull_down, pin_factory)
            backends["pir"] = "gpiozero"
        else:
            pir_input = MockDigitalInput(cfg.pir.pin)
            backends["pir"] = "mock"
        created.append(pir_input)

        for name, ch in cfg.relay.channels.items():
            if cfg.actuators_live:
                from hardware import real

                out: DigitalOutput = real.GpioZeroOutput(ch.pin, off_level, pin_factory)
                backends[f"relay.{name}"] = "gpiozero"
            else:
                out = MockDigitalOutput(ch.pin, off_level)
                backends[f"relay.{name}"] = "mock"
            created.append(out)
            outputs[name] = out

        if cfg.actuators_live:
            from hardware import real

            driver: ServoDriver = real.Pca9685ServoDriver(
                cfg.servo.address, cfg.servo.frequency_hz, cfg.servo.i2c_bus
            )
            backends["servo"] = "pca9685"
        else:
            driver = MockServoDriver()
            backends["servo"] = "mock"
        created.append(driver)
    except BaseException:
        # Partial construction: force any claimed relay output OFF, release all.
        for out in outputs.values():
            try:
                out.write(off_level)
            except Exception:
                log.exception("cleanup: relay OFF failed")
        for obj in reversed(created):
            try:
                obj.close()
            except Exception:
                log.exception("cleanup: close failed")
        if pin_factory is not None:
            try:
                pin_factory.close()
            except Exception:
                log.exception("cleanup: pin factory close failed")
        raise

    relays = RelayBoard(
        cfg.relay.channels,
        outputs,
        active_low=cfg.relay.active_low,
        watchdog_period_s=cfg.relay.watchdog_period_s,
        heartbeat_timeout_s=cfg.relay.heartbeat_timeout_s,
        clock=clock,
    )
    pir = PirSensor(
        cfg.pir.name,
        pir_input,
        debounce_s=cfg.pir.debounce_s,
        min_event_interval_s=cfg.pir.min_event_interval_s,
        warmup_s=cfg.pir.warmup_s,
        stuck_active_warn_s=cfg.pir.stuck_active_warn_s,
        clock=clock,
    )
    pan_tilt = PanTilt(
        ServoAxis("pan", cfg.servo.pan, driver, clock=clock),
        ServoAxis("tilt", cfg.servo.tilt, driver, clock=clock),
        driver,
        shutdown_behavior=cfg.servo.shutdown_behavior,
    )
    if cfg.actuators_live:
        unvalidated = cfg.unvalidated_items()
        if unvalidated:
            log.warning(
                "LIVE actuators with UNVALIDATED parameters (prototype, supervised tests only): %s",
                ", ".join(unvalidated),
            )
    log.info("hardware backends: %s", backends)
    return Hardware(
        pir=pir,
        relays=relays,
        projector=Projector(relays),
        siren=Siren(relays),
        pan_tilt=pan_tilt,
        actuators_live=cfg.actuators_live,
        backends=backends,
        pin_factory=pin_factory,
        motion_permitted=(not cfg.actuators_live) or cfg.permissions.servo_motion,
    )
