"""BeeGuard entry point.

    python main.py                      # run the controller (mock + dry-run by default)
    python main.py --duration 10        # run for 10 s, then shut down safely
    python main.py --check              # Stage 1 hardware self-check only
    python main.py --check --no-home    # self-check without commanding the servos
    python main.py --config my.toml     # custom config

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

from config import BeeGuardConfig, ConfigError, load_config
from core.controller import State, StartupError
from core.runtime import build_controller
from hardware.factory import build_hardware
from hardware.interfaces import HardwareError

log = logging.getLogger("beeguard")


def install_signal_handlers(on_stop: Callable[[], None]) -> None:
    """SIGINT/SIGTERM only set a stop flag; shutdown happens in the loop's finally."""

    def handler(signum: int, _frame: FrameType | None) -> None:
        log.warning("signal %d received: stopping", signum)
        on_stop()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def run_self_check(cfg: BeeGuardConfig, home: bool) -> int:
    hw = None
    try:
        hw = build_hardware(cfg)
        hw.open(home_servos=home)
        healthy = True
        for name, status in hw.health().items():
            if name == "pan_tilt" and not home:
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
    controller = build_controller(cfg)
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
    parser.add_argument("--config", help="path to a TOML config (default: configs/default.toml)")
    parser.add_argument("--check", action="store_true", help="hardware self-check only")
    parser.add_argument("--no-home", action="store_true", help="self-check without servo commands")
    parser.add_argument("--duration", type=float, help="stop after this many seconds")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=cfg.system.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log.info(
        "config %s: mode=%s dry_run=%s profile=%s deterrence=%s",
        cfg.source, cfg.system.mode, cfg.system.dry_run, cfg.system.profile,
        cfg.deterrence.enabled,
    )
    if args.check:
        return run_self_check(cfg, home=not args.no_home)
    return run_controller(cfg, args.duration)


if __name__ == "__main__":
    sys.exit(main())
