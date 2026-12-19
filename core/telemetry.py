"""Structured status messages (events, status file, cloud bridge).

Schema ``beeguard.status/3`` (JSON Schema: docs/telemetry/status.schema.json).
The control process never talks to the network: the separate cloud bridge
(``bridge/``) reads the event log and the periodic status file.

/3 (19 Dec 2026) adds ``run_id``, ``mode``, ``episode``, ``permissions``,
``human`` (replaces ``servo.human_lock``), ``health_alerts`` and ``loop``;
servo angles are labelled with their source (no position feedback).

Conventions: angles are logical degrees (0 = calibrated center), image
positions are normalized 0..1, durations in seconds. ``mono`` is the
device's monotonic clock; ``wall`` may be wrong when ``clock_synced`` is
not true (the Pi has no RTC). No images and no human positions are sent.
"""

from __future__ import annotations

import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

from core.aiming import AimStatus
from core.events import BOOT_ID
from hardware.interfaces import HealthStatus
from hardware.relay import RelayBoard
from hardware.servo import PanTilt
from vision.tracking import Track

SCHEMA = "beeguard.status/3"


def _r(x: float | None, nd: int = 2) -> float | None:
    return None if x is None else round(x, nd)


def target_info(track: Track | None) -> dict[str, Any] | None:
    if track is None:
        return None
    return {
        "track_id": track.track_id,
        "label": track.label,
        "confidence": _r(track.confidence, 3),
        "center": [_r(track.center[0], 3), _r(track.center[1], 3)],
        "bbox": [_r(v, 3) for v in track.bbox],
        "visible": track.matched,
    }


def servo_info(pan_tilt: PanTilt, motion_permitted: bool) -> dict[str, Any]:
    def target(axis: Any) -> float | None:
        phys = axis.target_physical
        return None if phys is None else _r(axis.to_logical(phys))

    return {
        "pan_deg": _r(pan_tilt.pan.current_logical),
        "tilt_deg": _r(pan_tilt.tilt.current_logical),
        # MG996R hobby servos report no position: these are the rate-limited
        # commanded angles (an estimate of where the platform is).
        "position_source": "commanded",
        "pan_target_deg": target(pan_tilt.pan),
        "tilt_target_deg": target(pan_tilt.tilt),
        "motion_permitted": motion_permitted,
        "fault": pan_tilt.fault_reason,
    }


def aim_info(aim: AimStatus | None) -> dict[str, Any] | None:
    if aim is None:
        return None
    return {
        "error_deg": [_r(aim.error_deg[0]), _r(aim.error_deg[1])],
        "aimed": aim.aimed,
        "moving": aim.moving,
        "out_of_reach": aim.out_of_reach,
    }


def deterrence_info(relays: RelayBoard, permitted: dict[str, bool]) -> dict[str, Any]:
    return {
        "light": relays.is_on("light"),
        "siren": relays.is_on("siren"),
        "light_remaining_s": _r(relays.remaining_s("light"), 1),
        "siren_remaining_s": _r(relays.remaining_s("siren"), 1),
        "light_permitted": permitted.get("light", False),
        "siren_permitted": permitted.get("siren", False),
        "relay_fault": relays.fault_reason,
    }


def health_info(health: dict[str, HealthStatus]) -> dict[str, Any]:
    return {name: {"ok": h.ok, "summary": h.summary} for name, h in health.items()}


def build_status(
    *,
    device_id: str,
    mono: float,
    state: str,
    track: Track | None,
    aim: AimStatus | None,
    pan_tilt: PanTilt,
    relays: RelayBoard,
    fault: str | None,
    tracks: int,
    live: bool,
    motion_permitted: bool,
    outputs_permitted: dict[str, bool],
    health: dict[str, HealthStatus],
    run_id: str = "",
    mode: dict[str, Any] | None = None,
    episode: dict[str, Any] | None = None,
    permissions: dict[str, bool] | None = None,
    human: dict[str, bool] | None = None,
    loop: dict[str, Any] | None = None,
    clock_synced: bool | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "device_id": device_id,
        "boot_id": BOOT_ID,
        "run_id": run_id,
        "mono": round(mono, 3),
        "wall": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "clock_synced": clock_synced,
        "state": state,
        "live_actuators": live,
        "mode": mode or {},
        "target": target_info(track),
        "tracks": tracks,
        "episode": episode,
        "aim": aim_info(aim),
        "servo": servo_info(pan_tilt, motion_permitted),
        "deterrence": deterrence_info(relays, outputs_permitted),
        "permissions": permissions or {},
        # Human safety mode as a system state only: no position, image or count.
        "human": human or {"present": False, "tracking_allowed": False, "notify": False},
        "health": health_info(health),
        "health_alerts": sorted(name for name, h in health.items() if not h.ok),
        "loop": loop or {},
        "fault": fault,
    }


class TelemetryOutbox:
    """Bounded, thread-safe queue of status messages for a future network bridge.

    Oldest messages are dropped when full (the newest state matters most);
    each message gets a monotonically increasing ``seq``.
    """

    def __init__(self, maxlen: int = 200) -> None:
        self._q: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._seq = 0
        self.dropped = 0

    def publish(self, message: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            msg = {**message, "seq": self._seq}
            if len(self._q) == self._q.maxlen:
                self.dropped += 1
            self._q.append(msg)
            return msg

    def drain(self, max_items: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            n = len(self._q) if max_items is None else min(max_items, len(self._q))
            return [self._q.popleft() for _ in range(n)]

    def __len__(self) -> int:
        with self._lock:
            return len(self._q)
