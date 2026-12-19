"""Real-time simulation of the BeeGuard controller for the backend/mobile integration (Stage 5C).

Runs the REAL control loop with MOCK hardware (no GPIO, no servos, no relays
switched: everything is simulated) and a scripted detector, so the event log
and the status file are produced exactly as on the device. Run the cloud
bridge as a separate process next to it:

    python tools/simulate.py --config configs/sim_bridge.toml --scenario boar
    python bridge_main.py   --config configs/sim_bridge.toml

Scenarios (times in seconds after start):

* ``idle``          nothing happens (heartbeats only)
* ``boar``          PIR at 2 s, wild boar in view 3..15 s -> deterrence -> target lost
* ``bear``          like ``boar`` with a bear (critical severity)
* ``human``         a person in view 3..15 s (never a threat; owner notification)
* ``human_and_boar`` person first, then a boar: animal priority, NO output switched on
  (outputs are not verified safe with a human present until Stage 6)
* ``human_during_deterrence`` boar deterred, a person appears at 7 s: unverified outputs off
* ``camera_stall``  inference hangs at 3 s -> vision health fails -> FAULT
* ``invalid_frames`` the boar is detected but the frames carry no image -> no media
* ``sequence``      boar, then (after the cooldown) a person
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import ConfigError, load_config  # noqa: E402
from core.controller import Controller  # noqa: E402
from core.runtime import build_controller  # noqa: E402
from vision.camera import MockFrameSource  # noqa: E402
from vision.detector import ScriptedDetector  # noqa: E402
from vision.types import Detection  # noqa: E402
from vision.worker import VisionWorker  # noqa: E402

log = logging.getLogger("beeguard.simulate")

CENTER = (0.42, 0.38, 0.58, 0.62)  # animal near the boresight: aiming converges quickly
FAR_LEFT = (0.02, 0.30, 0.12, 0.75)  # person away from the beam

# (start_s, end_s, label, confidence, bbox)
SCENARIOS: dict[str, list[tuple[float, float, str, float, tuple[float, float, float, float]]]] = {
    "idle": [],
    "boar": [(3, 15, "wild_boar", 0.91, CENTER)],
    "bear": [(3, 15, "bear", 0.94, CENTER)],
    "human": [(3, 15, "person", 0.88, FAR_LEFT)],
    "human_and_boar": [(2.5, 15, "person", 0.86, FAR_LEFT), (3, 15, "wild_boar", 0.9, CENTER)],
    "human_during_deterrence": [(3, 15, "wild_boar", 0.9, CENTER), (7, 15, "person", 0.86, FAR_LEFT)],
    "camera_stall": [],
    "invalid_frames": [(3, 15, "wild_boar", 0.91, CENTER)],  # detections, but no usable image
    "sequence": [(3, 15, "wild_boar", 0.91, CENTER), (50, 62, "person", 0.88, FAR_LEFT)],
}
PIR_AT = {"sequence": [2.0, 49.0], "idle": []}  # idle: no motion at all


def make_detector(scenario: str, t0: float) -> ScriptedDetector:
    script = SCENARIOS[scenario]

    def detect(_frame_id: int) -> list[Detection]:
        t = time.monotonic() - t0
        return [Detection(label, conf, bbox) for start, end, label, conf, bbox in script if start <= t < end]

    return ScriptedDetector(detect)


def run(cfg_paths: list[str], scenario: str, duration: float) -> int:
    try:
        cfg = load_config(*cfg_paths)
    except ConfigError as exc:
        log.error("config error: %s", exc)
        return 2
    if cfg.system.mode != "mock":
        log.error("tools/simulate.py only runs with system.mode = 'mock' (no real hardware)")
        return 2
    t0 = time.monotonic()
    detector = make_detector(scenario, t0)
    from media.synthetic import scene

    def image(i: int):  # type: ignore[no-untyped-def]
        # synthetic frames stamped "BEEGUARD SIMULASYON" (media can never pass for field footage)
        return None if scenario == "invalid_frames" else scene(i / 10.0, label=scenario)

    worker = VisionWorker(MockFrameSource(frame_interval_s=0.1, image_factory=image), detector)
    ctrl: Controller = build_controller(cfg, vision=worker)
    pir = ctrl._hw.pir._input  # noqa: SLF001  (mock input only)

    def drive() -> None:
        for at in PIR_AT.get(scenario, [2.0]):
            delay = at - (time.monotonic() - t0)
            if delay > 0 and ctrl._stop.wait(delay):  # noqa: SLF001
                return
            log.info("scenario %s: PIR motion at %.0f s", scenario, at)
            pir.set_level(True)
            if ctrl._stop.wait(1.0):  # noqa: SLF001
                return
            pir.set_level(False)
        if scenario == "camera_stall":
            ctrl._stop.wait(1.0)  # noqa: SLF001
            log.info("scenario camera_stall: inference hangs now")
            detector.block.clear()

    threading.Thread(target=drive, name="scenario", daemon=True).start()
    log.info("simulation '%s' for %.0f s (mock hardware, nothing physical is switched)", scenario, duration)
    try:
        ctrl.run(max_duration_s=duration)
    except KeyboardInterrupt:
        ctrl.request_stop()
    finally:
        detector.block.set()
    log.info("final state %s", ctrl.state.value)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="BeeGuard real-time simulation (mock hardware)")
    p.add_argument("--config", action="append", default=[], help="overlay TOML (repeatable)")
    p.add_argument("--scenario", choices=sorted(SCENARIOS), default="boar")
    p.add_argument("--duration", type=float, default=45.0)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return run(args.config, args.scenario, args.duration)


if __name__ == "__main__":
    sys.exit(main())
