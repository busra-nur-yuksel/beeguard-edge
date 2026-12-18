"""Closed-loop world simulator for tracking/aiming tests.

Animals and humans live at world angles (azimuth right-positive, elevation
up-positive, degrees). The simulated camera looks along the *actual* mock
servo pose, so commands change what the camera sees in the next frame:
a real closed loop. The simulator's true geometry (FOV, axis signs) can
differ from the configured one to test miscalibration.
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

    def add(self, body: Body) -> Body:
        self.bodies.append(body)
        return body

    def pose(self) -> tuple[float, float]:
        pt = self.h.hw.pan_tilt
        return (pt.pan.current_logical or 0.0, pt.tilt.current_logical or 0.0)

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
        """Advance the world, publish one frame, run controller ticks for ``dt``."""
        for b in self.bodies:
            b.az += b.v_az * dt
            b.el += b.v_el * dt
        self.h.vision.push(*self.detections(), human_checked=human_checked)
        for _ in range(ticks):
            self.h.tick(dt / ticks)

    def run(self, seconds: float, dt: float = 0.1, **kw) -> None:  # type: ignore[no-untyped-def]
        for _ in range(int(round(seconds / dt))):
            self.step(dt, **kw)
