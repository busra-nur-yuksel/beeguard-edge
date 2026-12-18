"""BeeGuard entry point.

    python main.py                      # run the controller (mock + dry-run by default)
    python main.py --duration 10        # run for 10 s, then shut down safely
    python main.py --check              # Stage 1 hardware self-check only
    python main.py --check --no-home    # self-check without commanding the servos
    python main.py --check --home       # real servos: home even without permissions.servo_motion
    python main.py --config my.toml     # overlay on configs/default.toml (repeatable)
    python main.py --config configs/wildlife.toml --source video --video clip.mp4
    python main.py --config configs/wildlife.toml --source images --images path/to/dir

Ctrl+C / SIGTERM: the control loop stops and the system shuts down safely
(outputs OFF first).
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from collections.abc import Callable
from types import FrameType
from typing import Any

from config import BeeGuardConfig, ConfigError, load_config
from core.controller import StartupError
from core.runtime import build_controller
from core.sdnotify import SystemdNotifier
from hardware.factory import build_hardware
from hardware.interfaces import HardwareError
from vision.detector import DetectorError

log = logging.getLogger("beeguard")


def install_signal_handlers(on_stop: Callable[[], None]) -> None:
    """SIGINT/SIGTERM only set a stop flag; shutdown happens in the loop's finally."""

    def handler(signum: int, _frame: FrameType | None) -> None:
        log.warning("signal %d received: stopping", signum)
        on_stop()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def run_self_check(cfg: BeeGuardConfig, home: bool) -> int:
    """Hardware self-check. Real servos are only homed when explicitly allowed (Y4)."""
    hw = None
    try:
        hw = build_hardware(cfg)
        if home and not hw.motion_permitted:
            log.warning("servo homing skipped: permissions.servo_motion is false (use --home)")
        hw.open(home_servos=home)
        healthy = True
        for name, status in hw.health().items():
            if name == "pan_tilt" and not (home and hw.motion_permitted):
                continue
            healthy &= status.ok
            log.info("health %-8s %s %s %s", name, "OK  " if status.ok else "FAIL",
                     status.summary, status.details)
        return 0 if healthy else 1
    except HardwareError as exc:
        log.error("hardware error: %s", exc)
        return 1
    finally:
        if hw is not None:
            hw.close()
        log.info("self-check finished")


def run_controller(cfg: BeeGuardConfig, duration_s: float | None) -> int:
    try:
        controller = build_controller(cfg, notifier=SystemdNotifier())
    except (DetectorError, HardwareError) as exc:
        log.error("cannot build the system: %s", exc)
        return 1
    install_signal_handlers(controller.request_stop)
    try:
        controller.run(max_duration_s=duration_s)
    except StartupError as exc:
        log.error("startup failed: %s", exc)
        return 1
    log.info("final state: %s", controller.snapshot())
    return 0 if controller.fault_reason is None else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BeeGuard controller")
    parser.add_argument(
        "--config", action="append", default=[],
        help="TOML overlay on configs/default.toml (repeatable, applied in order)",
    )
    parser.add_argument("--source", choices=("mock", "camera", "video", "images"),
                        help="override vision.source")
    parser.add_argument("--video", help="video file for --source video")
    parser.add_argument("--images", help="image folder for --source images")
    parser.add_argument("--check", action="store_true", help="hardware self-check only")
    parser.add_argument("--no-home", action="store_true", help="self-check without servo commands")
    parser.add_argument("--home", action="store_true",
                        help="self-check: home REAL servos even without permissions.servo_motion")
    parser.add_argument("--duration", type=float, help="stop after this many seconds")
    args = parser.parse_args(argv)

    overrides: dict[str, Any] = {}
    vision: dict[str, Any] = {}
    if args.source:
        vision["source"] = args.source
    if args.video:
        vision["video"] = {"path": args.video}
    if args.images:
        vision["images"] = {"directory": args.images}
    if vision:
        overrides["vision"] = vision
    try:
        cfg = load_config(*args.config, overrides=overrides)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=cfg.system.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log.info(
        "config %s: mode=%s dry_run=%s profile=%s deterrence=%s source=%s detector=%s",
        cfg.source, cfg.system.mode, cfg.system.dry_run, cfg.system.profile,
        cfg.deterrence.enabled, cfg.vision.source, cfg.vision.detector,
    )
    if args.check:
        if args.home and cfg.actuators_live:
            # explicit operator request for a supervised test
            from dataclasses import replace

            cfg = replace(cfg, permissions=replace(cfg.permissions, servo_motion=True))
        return run_self_check(cfg, home=not args.no_home)
    return run_controller(cfg, args.duration)


if __name__ == "__main__":
    sys.exit(main())
