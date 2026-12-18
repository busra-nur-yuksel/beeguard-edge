"""Structured status snapshots for logs today and a mobile app later.

The ``status`` event has a versioned, flat-enough schema (``SCHEMA``) so a
future app/bridge (MQTT, LoRaWAN, HTTP) can forward it unchanged. No
network integration exists yet. Angles are logical degrees (0 = calibrated
center); image positions are normalized 0..1. No images are included.
"""

from __future__ import annotations

from typing import Any

from core.aiming import AimStatus
from hardware.relay import RelayBoard
from hardware.servo import PanTilt
from vision.tracking import Track

SCHEMA = "beeguard.status/1"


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


def servo_info(pan_tilt: PanTilt) -> dict[str, Any]:
    def target(axis: Any) -> float | None:
        phys = axis.target_physical
        return None if phys is None else _r(axis.to_logical(phys))

    return {
        "pan_deg": _r(pan_tilt.pan.current_logical),
        "tilt_deg": _r(pan_tilt.tilt.current_logical),
        "pan_target_deg": target(pan_tilt.pan),
        "tilt_target_deg": target(pan_tilt.tilt),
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


def deterrence_info(relays: RelayBoard) -> dict[str, Any]:
    return {
        "light": relays.is_on("light"),
        "siren": relays.is_on("siren"),
        "light_remaining_s": _r(relays.remaining_s("light"), 1),
        "siren_remaining_s": _r(relays.remaining_s("siren"), 1),
        "relay_fault": relays.fault_reason,
    }


def build_status(
    *,
    state: str,
    track: Track | None,
    aim: AimStatus | None,
    pan_tilt: PanTilt,
    relays: RelayBoard,
    fault: str | None,
    tracks: int,
    live: bool,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "state": state,
        "live_actuators": live,
        "target": target_info(track),
        "tracks": tracks,
        "aim": aim_info(aim),
        "servo": servo_info(pan_tilt),
        "deterrence": deterrence_info(relays),
        "fault": fault,
    }
