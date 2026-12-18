"""Closed-loop visual aiming of the pan-tilt platform.

Camera, projector and siren share the moving platform, so "aimed" means:
the target's image position coincides with the boresight point
(``aim_x``, ``aim_y``) within ``on_target_deg``.

Control law (per fresh frame of the selected target):

1. image position -> angle error with a pinhole model (``hfov``/``vfov``,
   ``pan_sign``/``tilt_sign``);
2. latency compensation: the error is relative to the platform pose *at
   capture time* (from :class:`PoseHistory`), not to the current pose;
3. proportional correction (gain <= 1, no overshoot by design), limited to
   ``max_step_deg`` per frame, with a deadband and resume hysteresis;
4. the servo layer adds clamping to the mechanical limits and its own speed
   limit and deadband.

Nothing here can switch an output: aiming only produces the ``aimed`` flag
that the controller requires before deterrence.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from config import AimingConfig, SearchConfig
from hardware.servo import PanTilt, ServoAxis


def _target_logical(axis: ServoAxis) -> float:
    phys = axis.target_physical
    return 0.0 if phys is None else axis.to_logical(phys)


def _current_logical(axis: ServoAxis) -> float:
    cur = axis.current_logical
    return 0.0 if cur is None else cur


class CameraGeometry:
    def __init__(self, cfg: AimingConfig) -> None:
        self._cfg = cfg
        self._kx = 2.0 * math.tan(math.radians(cfg.hfov_deg) / 2.0)
        self._ky = 2.0 * math.tan(math.radians(cfg.vfov_deg) / 2.0)

    def _angle_x(self, u: float) -> float:
        return math.degrees(math.atan((u - 0.5) * self._kx))

    def _angle_y(self, v: float) -> float:
        return math.degrees(math.atan((0.5 - v) * self._ky))  # image y grows downwards

    def angle_error(self, u: float, v: float) -> tuple[float, float]:
        """Logical (pan, tilt) correction in degrees that brings (u, v) to the aim point."""
        c = self._cfg
        ex = self._angle_x(u) - self._angle_x(c.aim_x)
        ey = self._angle_y(v) - self._angle_y(c.aim_y)
        return (c.pan_sign * ex, c.tilt_sign * ey)


class PoseHistory:
    """Recent platform poses (logical degrees) to look up the pose at capture time."""

    def __init__(self, maxlen: int = 400) -> None:
        self._poses: deque[tuple[float, float, float]] = deque(maxlen=maxlen)

    def record(self, t: float, pan: float, tilt: float) -> None:
        self._poses.append((t, pan, tilt))

    def at(self, t: float) -> tuple[float, float] | None:
        """Latest pose recorded at or before ``t``; None if ``t`` is older than the history."""
        found = None
        for pt, pan, tilt in self._poses:
            if pt <= t:
                found = (pan, tilt)
            else:
                break
        return found

    def clear(self) -> None:
        self._poses.clear()


@dataclass(frozen=True)
class AimStatus:
    error_deg: tuple[float, float]
    aimed: bool
    moving: bool
    out_of_reach: bool
    target_abs_deg: tuple[float, float]
    """Estimated target direction in platform coordinates (pose + error)."""


class AimController:
    def __init__(self, cfg: AimingConfig, pan_tilt: PanTilt) -> None:
        self._cfg = cfg
        self._pt = pan_tilt
        self._geo = CameraGeometry(cfg)
        self._abs_history: deque[tuple[float, float, float]] = deque(maxlen=50)
        self.reset()

    def reset(self) -> None:
        """Forget the current target (new target or target lost)."""
        self._on_count = 0
        self._holding = True
        self._off_target_since: float | None = None
        self._abs_history.clear()
        self.last: AimStatus | None = None

    @property
    def aimed(self) -> bool:
        return self.last is not None and self.last.aimed

    def off_target_for(self, now: float) -> float:
        return 0.0 if self._off_target_since is None else now - self._off_target_since

    def update(
        self,
        center: tuple[float, float],
        captured_at: float,
        pose: tuple[float, float],
        now: float,
        move: bool = True,
        stationary: bool = True,
    ) -> AimStatus:
        """Evaluate the aim error; command the platform only if ``move`` is allowed.

        On-target frames only count while the platform is ``stationary``: a
        frame taken while it was still turning cannot prove the final aim.
        """
        cfg = self._cfg
        ex, ey = self._geo.angle_error(*center)
        err = max(abs(ex), abs(ey))
        target_abs = (pose[0] + ex, pose[1] + ey)
        self._abs_history.append((captured_at, *target_abs))

        on = err <= cfg.on_target_deg
        self._on_count = self._on_count + 1 if (on and stationary) else 0
        aimed = self._on_count >= cfg.on_target_frames
        if on:
            self._off_target_since = None
        elif self._off_target_since is None:
            self._off_target_since = now

        threshold = cfg.resume_deg if self._holding else cfg.deadband_deg
        moving = err > threshold
        self._holding = not moving
        out_of_reach = False
        if cfg.enabled and moving and move:
            lo_p, hi_p = self._pt.pan.logical_limits
            lo_t, hi_t = self._pt.tilt.logical_limits
            desired = (pose[0] + cfg.pan_gain * ex, pose[1] + cfg.tilt_gain * ey)
            margin = cfg.on_target_deg
            out_of_reach = not (lo_p - margin <= target_abs[0] <= hi_p + margin
                                and lo_t - margin <= target_abs[1] <= hi_t + margin)
            cur = (_target_logical(self._pt.pan), _target_logical(self._pt.tilt))
            step = cfg.max_step_deg
            command = tuple(c + max(-step, min(step, d - c)) for c, d in zip(cur, desired))
            self._pt.set_target(command[0], command[1])
        self.last = AimStatus((ex, ey), aimed, moving, out_of_reach, target_abs)
        return self.last

    def target_velocity(self) -> tuple[float, float]:
        """Target angular velocity (deg/s) estimated over the recent history."""
        if len(self._abs_history) < 2:
            return (0.0, 0.0)
        t0, p0, q0 = self._abs_history[0]
        t1, p1, q1 = self._abs_history[-1]
        dt = t1 - t0
        if dt <= 0:
            return (0.0, 0.0)
        return ((p1 - p0) / dt, (q1 - q0) / dt)

    def hold(self) -> None:
        """Freeze the platform where it is now (e.g. a human is visible)."""
        self._pt.set_target(_current_logical(self._pt.pan), _current_logical(self._pt.tilt))
        self._holding = True

    def home(self) -> None:
        """Return to the calibrated center (the servo layer limits the speed)."""
        self._pt.set_target(0.0, 0.0)
        self._holding = True


class SearchPlanner:
    """Bounded re-search after losing a target (outputs are always OFF then).

    Waits ``hold_s`` at the last known direction, then follows the last
    estimated target motion at most ``speed_dps`` and never farther than
    ``max_offset_deg`` from the last known direction; ends after
    ``timeout_s``. The servo layer still clamps to the mechanical limits.
    """

    def __init__(self, cfg: SearchConfig) -> None:
        self._cfg = cfg
        self._start: float | None = None
        self._origin = (0.0, 0.0)
        self._velocity = (0.0, 0.0)

    @property
    def active(self) -> bool:
        return self._start is not None

    def start(self, origin: tuple[float, float], velocity: tuple[float, float], now: float) -> None:
        if not self._cfg.enabled:
            return
        speed = math.hypot(*velocity)
        if speed > self._cfg.speed_dps:
            velocity = (velocity[0] * self._cfg.speed_dps / speed, velocity[1] * self._cfg.speed_dps / speed)
        self._start, self._origin, self._velocity = now, origin, velocity

    def stop(self) -> None:
        self._start = None

    def target(self, now: float) -> tuple[float, float] | None:
        """Where to point now; None when the search is over (or not active)."""
        if self._start is None:
            return None
        t = now - self._start
        if t > self._cfg.timeout_s:
            self._start = None
            return None
        moving_t = max(0.0, t - self._cfg.hold_s)
        lim = self._cfg.max_offset_deg
        return tuple(  # type: ignore[return-value]
            o + max(-lim, min(lim, v * moving_t)) for o, v in zip(self._origin, self._velocity)
        )
