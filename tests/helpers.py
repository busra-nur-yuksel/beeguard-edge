"""Shared helpers for controller / integration tests (mock hardware only)."""

from __future__ import annotations

import copy
import os
from typing import Any

from config import BeeGuardConfig, parse_config
from core.controller import Controller
from core.events import MemoryRecorder
from hardware.factory import Hardware, build_hardware
from hardware.interfaces import HealthStatus
from hardware.mock import MockDigitalInput, MockDigitalOutput
from vision.types import Detection, VisionResult

from .conftest import default_raw

# Audit D5: real-time thresholds scale with this factor on slow/loaded machines
# (e.g. BEEGUARD_TEST_TIME_SCALE=3 on a busy Raspberry Pi). Default 1.0.
TIME_SCALE = float(os.environ.get("BEEGUARD_TEST_TIME_SCALE", "1.0"))

BOAR = "wild_boar"
BADGER = "badger"
HEDGEHOG = "hedgehog"
HUMAN = "person"


def sim_raw(**sections: dict[str, Any]) -> dict[str, Any]:
    """Default config + test species + deterrence enabled (mock actuators only)."""
    raw = default_raw()
    raw["pir"]["warmup_s"] = 0.0
    raw["persistence"] = {"enabled": False}  # no shared state file between tests
    raw["telemetry"]["status_file"] = ""  # no shared status file between tests
    raw["controller"].update(cooldown_s=5.0, detecting_timeout_s=5.0, max_tracking_s=10.0)
    raw["deterrence"]["enabled"] = True
    raw["deterrence"]["species"] = {
        BOAR: {"allowed": True, "min_confidence": 0.6, "light_s": 4.0, "siren_s": 2.0, "priority": 2},
        BADGER: {"allowed": True, "min_confidence": 0.6, "light_s": 3.0, "siren_s": 0.0, "priority": 1},
        HEDGEHOG: {"allowed": False},
    }
    for name, values in sections.items():
        raw.setdefault(name, {}).update(copy.deepcopy(values))
    return raw


def sim_cfg(**sections: dict[str, Any]) -> BeeGuardConfig:
    return parse_config(sim_raw(**sections))


def det(label: str, confidence: float = 0.9, bbox=(0.4, 0.4, 0.6, 0.6)) -> Detection:  # type: ignore[no-untyped-def]
    return Detection(label, confidence, bbox)


class FakeVision:
    """Deterministic VisionFeed: tests push results explicitly."""

    def __init__(self, clock) -> None:  # type: ignore[no-untyped-def]
        self._clock = clock
        self.active = False
        self.started = False
        self.stopped = False
        self.healthy = True
        self.activations = 0
        self._latest: VisionResult | None = None
        self._next_id = 0

    def start(self) -> None:
        self.started = True

    def set_active(self, active: bool) -> None:
        if active and not self.active:
            self.activations += 1
        self.active = active
        if not active:
            self._latest = None

    def latest(self) -> VisionResult | None:
        return self._latest

    def health(self) -> HealthStatus:
        return HealthStatus(self.healthy, "ok" if self.healthy else "dead")

    def stop(self) -> None:
        self.stopped = True

    def push(
        self,
        *detections: Detection,
        ok: bool = True,
        rejected: tuple[str, ...] = (),
        human_checked: bool = False,
        age_s: float = 0.0,
    ) -> None:
        """Publish one result now (ignored while inactive, like the real worker).

        ``rejected`` simulates a quality-gate rejection (camera alive, image
        unusable); ``age_s`` makes the image older than its completion time.
        """
        if not self.active:
            return
        self._next_id += 1
        now = self._clock()
        error = None if ok or rejected else "sim error"
        self._latest = VisionResult(
            self._next_id,
            now - age_s,
            now,
            ok,
            tuple(detections) if ok else (),
            error,
            rejected=() if ok else rejected,
            human_checked=human_checked,
        )


class Harness:
    def __init__(self, clock, cfg: BeeGuardConfig | None = None, start: bool = True) -> None:  # type: ignore[no-untyped-def]
        self.clock = clock
        self.cfg = cfg or sim_cfg()
        self.hw: Hardware = build_hardware(self.cfg, clock=clock)
        self.vision = FakeVision(clock)
        self.rec = MemoryRecorder(clock)
        self.ctrl = Controller(self.cfg, self.hw, self.vision, self.rec, clock=clock)
        if start:
            self.ctrl.start()

    # ---- hardware access ----
    @property
    def pir_pin(self) -> MockDigitalInput:
        return self.hw.pir._input  # type: ignore[attr-defined,return-value]  # noqa: SLF001

    def out(self, name: str) -> MockDigitalOutput:
        return self.hw.relays._outputs[name]  # type: ignore[return-value]  # noqa: SLF001

    def relay_low_ever(self) -> bool:
        return any(level is False for n in ("light", "siren") for level in self.out(n).history)

    def outputs_off(self) -> bool:
        return self.out("light").level is True and self.out("siren").level is True

    # ---- driving ----
    def tick(self, dt: float = 0.05, n: int = 1) -> None:
        for _ in range(n):
            self.clock.advance(dt)
            self.ctrl.tick()

    def motion(self) -> None:
        """Debounced PIR rising edge, then release the line."""
        self.pir_pin.set_level(True)
        self.tick(n=3)  # > debounce_s even with float rounding
        self.pir_pin.set_level(False)
        self.tick()

    def frames(self, *detections: Detection, n: int = 1, dt: float = 0.2) -> None:
        for _ in range(n):
            self.vision.push(*detections)
            self.tick(dt)

    def to_tracking(self, label: str = BOAR) -> None:
        self.motion()
        self.frames(det(label), n=self.cfg.vision.confirm_frames)

    def to_deterrence(self, label: str = BOAR) -> None:
        self.to_tracking(label)
        self.frames(det(label))
