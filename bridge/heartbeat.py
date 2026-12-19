"""Heartbeat payload from the controller's status file (Stage 5B + 5D).

Never reports a healthy device from a missing, unreadable, stale or
other-boot status file: then ``detectionStatus = "error"`` and
``systemStatus.controllerRunning = false``.

``systemStatus`` (5D, ``beeguard.device-status/1``) is what the mobile device
detail screen shows. It contains no personal data: the human safety mode is a
boolean system state; no human position, image or count is ever included.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from config import BeeGuardConfig
from bridge.source import StatusView

DEVICE_STATUS_SCHEMA = "beeguard.device-status/1"


def model_version(cfg: BeeGuardConfig) -> str:
    if cfg.vision.detector == "none":
        return "none"
    if cfg.vision.detector != "yolo":
        return f"{cfg.vision.detector}-detector"
    return Path(cfg.vision.wildlife_model.path).stem[:64]


def camera_and_detection(view: StatusView) -> tuple[str, str]:
    if not view.fresh or view.status is None:
        return "unknown", "error"  # controller not running (or unknown): never "healthy"
    st = view.status
    state = st.get("state")
    if state == "SHUTDOWN":
        return "offline", "stopped"
    vision = (st.get("health") or {}).get("vision")
    camera = "unknown" if vision is None else ("online" if vision.get("ok") else "error")
    if state == "FAULT":
        return camera, "error"
    if camera == "error":
        return camera, "error"
    return camera, "running"


def system_status(view: StatusView, updated_at: str | None) -> dict[str, Any]:
    if not view.fresh or view.status is None:
        return {
            "schema": DEVICE_STATUS_SCHEMA,
            "controllerRunning": False,
            "reason": view.reason,
            "statusAgeS": None if view.age_s is None else round(view.age_s, 1),
            "updatedAt": None,
        }
    st = view.status
    health = st.get("health") or {}
    mode = st.get("mode") or {}
    servo = st.get("servo") or {}
    det = st.get("deterrence") or {}
    perms = st.get("permissions") or {}
    target = st.get("target")
    episode = st.get("episode")
    animal = None
    if episode:
        animal = {"animalClass": episode.get("label"), "confidence": episode.get("confidence")}
    elif target:
        animal = {"animalClass": target.get("label"), "confidence": target.get("confidence")}

    def ok(name: str) -> bool | None:
        h = health.get(name)
        return None if h is None else bool(h.get("ok"))

    return {
        "schema": DEVICE_STATUS_SCHEMA,
        "controllerRunning": st.get("state") != "SHUTDOWN",
        "state": st.get("state"),
        "simulated": bool(mode.get("simulated", True)),
        "liveActuators": bool(st.get("live_actuators", False)),
        "systemMode": mode.get("system_mode"),
        "profile": mode.get("profile"),
        "deterrenceEnabled": bool(mode.get("deterrence_enabled", False)),
        "cameraHealthy": ok("vision"),
        "relaysHealthy": ok("relays"),
        "servosHealthy": ok("pan_tilt"),
        "pirHealthy": ok("pir"),
        "animal": animal,
        "servo": {
            "panDeg": servo.get("pan_deg"),
            "tiltDeg": servo.get("tilt_deg"),
            "positionSource": servo.get("position_source", "commanded"),
        },
        "outputs": {"light": bool(det.get("light")), "siren": bool(det.get("siren"))},
        "permissions": {
            "servoMotion": bool(perms.get("servo_motion")),
            "humanTracking": bool(perms.get("human_tracking")),
            "light": bool(perms.get("light")),
            "siren": bool(perms.get("siren")),
        },
        "humanSafetyActive": bool((st.get("human") or {}).get("present")),
        "fault": st.get("fault"),
        "healthAlerts": list(st.get("health_alerts") or []),
        "statusAgeS": None if view.age_s is None else round(view.age_s, 1),
        "updatedAt": updated_at,
    }


def heartbeat_payload(cfg: BeeGuardConfig, view: StatusView, updated_at: str | None) -> dict[str, Any]:
    camera, detection = camera_and_detection(view)
    return {
        "firmwareVersion": cfg.bridge.firmware_version[:32],
        "modelVersion": model_version(cfg),
        "cameraStatus": camera,
        "detectionStatus": detection,
        "batteryLevel": None,  # not measured on this prototype
        "systemStatus": system_status(view, updated_at),
    }
