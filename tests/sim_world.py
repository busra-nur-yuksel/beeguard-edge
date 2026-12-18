"""Closed-loop world simulator for tracking/aiming tests.

Animals and humans live at world angles (azimuth right-positive, elevation
up-positive, degrees). The simulated camera looks along the *actual* mock
servo pose, so commands change what the camera sees in the next frame:
a real closed loop. The simulator's true geometry (FOV, axis signs) can
differ from the configured one to test miscalibration.

Physical servo model (audit Y3): the real platform follows the *commanded*
angle with a pure delay (``servo_lag_s``) and a lower slew rate
(``servo_speed_dps``); the camera looks along the PHYSICAL pose while the
controller only knows the commanded one. Frames can arrive with jittered
intervals (``fps_jitter``) and an inference latency (``latency_s``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from vision.types import Detection

from .helpers import Harness


@dataclass
class Body:
    label: str
    az: float
    el: float
    confidence: float = 0.9
    size_deg: float = 6.0
    v_az: float = 0.0  # deg/s
    v_el: float = 0.0
    visible: bool = True


class WorldSim:
    def __init__(
        self,
        h: Harness,
        *,
        hfov_deg: float = 62.2,
        vfov_deg: float = 48.8,
        pan_sign: int = 1,
        tilt_sign: int = 1,
        jitter: float = 0.0,
        seed: int = 0,
        servo_lag_s: float | None = None,
        servo_speed_dps: float = 1000.0,
        fps_jitter: float = 0.0,
        latency_s: float = 0.0,
    ) -> None:
        self.h = h
        self.bodies: list[Body] = []
        self._kx = 2 * math.tan(math.radians(hfov_deg) / 2)
        self._ky = 2 * math.tan(math.radians(vfov_deg) / 2)
        self._hfov, self._vfov = hfov_deg, vfov_deg
        self._pan_sign, self._tilt_sign = pan_sign, tilt_sign
        self._jitter = jitter
        import random

        self._rng = random.Random(seed)
        self.max_abs_error: list[float] = []
        self._physical = servo_lag_s is not None
        self._lag = servo_lag_s or 0.0
        self._speed = servo_speed_dps
        self._fps_jitter = fps_jitter
        self._latency = latency_s
        self._cmd_history: list[tuple[float, float, float]] = []
        self.actual = self._commanded()
        self.pan_reversals = 0
        self._last_pan_dir = 0

    def add(self, body: Body) -> Body:
        self.bodies.append(body)
        return body

    def _commanded(self) -> tuple[float, float]:
        pt = self.h.hw.pan_tilt
        return (pt.pan.current_logical or 0.0, pt.tilt.current_logical or 0.0)

    def pose(self) -> tuple[float, float]:
        """Pose the camera actually has (physical model if enabled)."""
        return self.actual if self._physical else self._commanded()

    def _advance_physical(self, dt: float) -> None:
        now = self.h.clock.now
        cmd = self._commanded()
        self._cmd_history.append((now, *cmd))
        while len(self._cmd_history) > 2 and self._cmd_history[1][0] <= now - self._lag - 1.0:
            self._cmd_history.pop(0)  # keep only what the delay model needs
        if not self._physical:
            return
        delayed = cmd
        for t, p, q in reversed(self._cmd_history):
            if t <= now - self._lag:
                delayed = (p, q)
                break
        else:
            delayed = self._cmd_history[0][1:]  # type: ignore[assignment]
        step = self._speed * dt
        new = tuple(a + max(-step, min(step, d - a)) for a, d in zip(self.actual, delayed))
        direction = (new[0] > self.actual[0]) - (new[0] < self.actual[0])
        if direction and self._last_pan_dir and direction != self._last_pan_dir:
            self.pan_reversals += 1
        if direction:
            self._last_pan_dir = direction
        self.actual = new  # type: ignore[assignment]

    def _tick(self, dt: float) -> None:
        self.h.tick(dt)
        self._advance_physical(dt)

    def project(self, b: Body) -> tuple[float, float] | None:
        pan, tilt = self.pose()
        cam_az, cam_el = self._pan_sign * pan, self._tilt_sign * tilt
        daz, del_ = b.az - cam_az, b.el - cam_el
        if abs(daz) >= 89 or abs(del_) >= 89:
            return None
        u = 0.5 + math.tan(math.radians(daz)) / self._kx
        v = 0.5 - math.tan(math.radians(del_)) / self._ky
        if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
            return None
        if self._jitter:
            u += self._rng.uniform(-self._jitter, self._jitter)
            v += self._rng.uniform(-self._jitter, self._jitter)
        return (u, v)

    def angular_error(self, b: Body) -> float:
        pan, tilt = self.pose()
        return max(abs(b.az - self._pan_sign * pan), abs(b.el - self._tilt_sign * tilt))

    def detections(self) -> list[Detection]:
        out = []
        for b in self.bodies:
            if not b.visible:
                continue
            c = self.project(b)
            if c is None:
                continue
            hw, hh = b.size_deg / self._hfov / 2, b.size_deg / self._vfov / 2
            bbox = (max(0.0, c[0] - hw), max(0.0, c[1] - hh), min(1.0, c[0] + hw), min(1.0, c[1] + hh))
            out.append(Detection(b.label, b.confidence, bbox))
        return out

    def step(self, dt: float = 0.1, *, human_checked: bool = False, ticks: int = 2) -> None:
        """Advance the world, capture a frame, deliver it after ``latency_s``, tick for ``dt``."""
        if self._fps_jitter:
            dt *= 1.0 + self._rng.uniform(-self._fps_jitter, self._fps_jitter)
        for b in self.bodies:
            b.az += b.v_az * dt
            b.el += b.v_el * dt
        detections = self.detections()  # image taken now, with the current physical pose
        tick_dt = dt / ticks
        elapsed = 0.0
        while elapsed + 1e-9 < min(self._latency, dt):
            self._tick(tick_dt)
            elapsed += tick_dt
        self.h.vision.push(*detections, human_checked=human_checked, age_s=elapsed)
        while elapsed + 1e-9 < dt:
            self._tick(tick_dt)
            elapsed += tick_dt

    def run(self, seconds: float, dt: float = 0.1, **kw) -> None:  # type: ignore[no-untyped-def]
        for _ in range(int(round(seconds / dt))):
            self.step(dt, **kw)
