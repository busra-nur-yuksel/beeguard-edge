"""BeeGuard entry point.

Stage 1 provides only a hardware self-check: load config, open the hardware
layer (relays forced OFF, servos homed), print health, shut down safely.
The full state machine arrives in Stage 2.

    python main.py                      # mock + dry-run (default config)
    python main.py --config my.toml     # custom config
    python main.py --no-home            # do not command servos at all
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from types import FrameType

from config import ConfigError, load_config
from hardware.factory import build_hardware
from hardware.interfaces import HardwareError

log = logging.getLogger("beeguard")


class ShutdownRequested(Exception):
    """Raised from a signal handler so that `finally` blocks run."""


def _on_signal(signum: int, _frame: FrameType | None) -> None:
    raise ShutdownRequested(f"signal {signum}")


def install_signal_handlers() -> None:
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BeeGuard hardware self-check (Stage 1)")
    parser.add_argument("--config", help="path to a TOML config (default: configs/default.toml)")
    parser.add_argument("--no-home", action="store_true", help="do not command the servos")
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
        "config %s: mode=%s dry_run=%s profile=%s",
        cfg.source, cfg.system.mode, cfg.system.dry_run, cfg.system.profile,
    )
    install_signal_handlers()

    hw = None
    try:
        hw = build_hardware(cfg)
        hw.open(home_servos=not args.no_home)
        healthy = True
        for name, status in hw.health().items():
            if name == "pan_tilt" and args.no_home:
                continue
            healthy &= status.ok
            log.info("health %-8s %s %s %s", name, "OK  " if status.ok else "FAIL", status.summary, status.details)
        return 0 if healthy else 1
    except ShutdownRequested as exc:
        log.warning("shutdown requested (%s)", exc)
        return 130
    except HardwareError as exc:
        log.error("hardware error: %s", exc)
        return 1
    finally:
        if hw is not None:
            hw.close()
        log.info("shutdown complete")


if __name__ == "__main__":
    sys.exit(main())
