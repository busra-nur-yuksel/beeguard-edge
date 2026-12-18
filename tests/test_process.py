"""Process-level and long-run behaviour (audit test gaps)."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from config import DEFAULT_CONFIG_PATH
from core.controller import State
from core.runtime import build_controller
from vision.camera import MockFrameSource
from vision.detector import ScriptedDetector
from vision.worker import VisionWorker

from .conftest import ROOT
from .helpers import BOAR, TIME_SCALE, Harness, det, sim_cfg
from .sim_world import Body, WorldSim


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot deliver SIGTERM to a Python handler")
def test_sigterm_shuts_down_cleanly(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = tmp_path / "t.toml"
    cfg.write_text(f'[events]\ndirectory = "{tmp_path.as_posix()}"\n[persistence]\nenabled = false\n',
                   encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(ROOT / "main.py"), "--config", str(cfg)],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(3.0)
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert "shutdown complete" in err or "final state" in err
    events = "".join(f.read_text(encoding="utf-8") for f in tmp_path.glob("events-*.jsonl"))
    assert '"type": "shutdown"' in events


class CountingRecorder:
    def __init__(self) -> None:
        self.count = 0
        self.types: dict[str, int] = {}

    def record(self, type: str, **data: Any) -> None:
        self.count += 1
        self.types[type] = self.types.get(type, 0) + 1

    def close(self) -> None:
        pass


def test_two_hour_soak_keeps_structures_bounded(clock) -> None:  # type: ignore[no-untyped-def]
    from core.controller import Controller

    h = Harness(clock, sim_cfg(pir={"min_event_interval_s": 1.0}, controller={"cooldown_s": 5.0}), start=False)
    rec = CountingRecorder()
    h.ctrl = Controller(h.cfg, h.hw, h.vision, rec, clock=clock)  # type: ignore[arg-type]
    h.ctrl.start()
    sim = WorldSim(h, fps_jitter=0.2, seed=7)
    animal = sim.add(Body(BOAR, az=5.0, el=0.0, v_az=0.5))
    for minute in range(120):
        animal.visible = minute % 3 == 0  # an animal every third minute
        animal.az = -10.0 + (minute % 7) * 3
        h.motion()
        sim.run(60.0, dt=0.25)
    ctrl = h.ctrl
    assert len(ctrl._poses._poses) <= 400  # noqa: SLF001
    assert len(ctrl._aimer._abs_history) <= 50  # noqa: SLF001
    assert len(ctrl.tracker.tracks) <= 5
    assert len(ctrl.outbox) <= h.cfg.telemetry.outbox_size
    assert ctrl._errors.count() <= h.cfg.controller.max_transient_errors  # noqa: SLF001
    assert rec.types.get("deterrence_started", 0) <= 2 * 6  # hourly cap respected
    assert ctrl.state is not State.FAULT


def test_control_loop_keeps_pace_under_cpu_heavy_inference(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A detector that burns CPU *while holding the GIL* must not starve the loop."""

    def burn(_fid: int):  # type: ignore[no-untyped-def]
        end = time.perf_counter() + 0.15
        x = 0
        while time.perf_counter() < end:
            x += 1  # pure Python: holds the GIL most of the time
        return [det(BOAR)]

    cfg = sim_cfg(relay={"heartbeat_timeout_s": 0.5}, controller={"loop_period_s": 0.02},
                  pir={"debounce_s": 0.0}, events={"directory": str(tmp_path)})
    worker = VisionWorker(MockFrameSource(frame_interval_s=0.0), ScriptedDetector(burn))
    from core.events import MemoryRecorder

    rec = MemoryRecorder()
    ctrl = build_controller(cfg, recorder=rec, vision=worker)
    stamps: list[float] = []
    original = ctrl.tick

    def timed_tick() -> None:
        stamps.append(time.monotonic())
        original()

    ctrl.tick = timed_tick  # type: ignore[method-assign]
    t = threading.Thread(target=ctrl.run, daemon=True)
    t.start()
    time.sleep(0.3)
    ctrl._hw.pir._input.set_level(True)  # noqa: SLF001
    time.sleep(3.0)
    ctrl.request_stop()
    t.join(10)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    # Loop gaps must stay below the heartbeat timeout (else outputs would be cut).
    # Measured: ~0.1 s alone, up to ~0.4 s while the whole suite + torch run in parallel.
    assert max(gaps) < 0.5 * min(TIME_SCALE, 1.9)
    # Windows timers alone limit a 20 ms loop to ~30 ticks/s; measured with this
    # GIL-holding detector: ~20 ticks/s. Safety needs >= 2/s (heartbeat 0.5 s).
    assert len(stamps) / 3.3 >= 10.0
    assert not any(e.data.get("reason") == "heartbeat lost" for e in rec.of_type("deterrence_stopped"))


def test_default_config_path_exists() -> None:
    assert DEFAULT_CONFIG_PATH.is_file()
