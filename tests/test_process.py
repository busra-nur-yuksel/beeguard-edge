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
from .helpers import BOAR, Harness, det, sim_cfg
from .sim_world import Body, WorldSim


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot deliver SIGTERM to a Python handler")
def test_sigterm_shuts_down_cleanly(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = tmp_path / "t.toml"
    cfg.write_text(f'[events]\ndirectory = "{tmp_path.as_posix()}"\n[persistence]\nenabled = false\n'
                   f'[telemetry]\nstatus_file = "{(tmp_path / "status.json").as_posix()}"\n',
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


def _run_timed(cfg, detector, seconds: float, before_motion=None):  # type: ignore[no-untyped-def]
    """Run the real control loop in a thread; return (tick start stamps, controller, recorder)."""
    from core.events import MemoryRecorder

    worker = VisionWorker(MockFrameSource(frame_interval_s=0.0), detector)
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
    if before_motion is not None:
        before_motion(ctrl)
    time.sleep(seconds)
    ctrl.request_stop()
    t.join(10)
    return stamps, ctrl, rec


HEARTBEAT_S = 0.5


def _timing_cfg(tmp_path):  # type: ignore[no-untyped-def]
    return sim_cfg(relay={"heartbeat_timeout_s": HEARTBEAT_S}, controller={"loop_period_s": 0.02},
                   pir={"debounce_s": 0.0}, events={"directory": str(tmp_path)})


def _assert_loop_kept_pace(stamps, ctrl, rec) -> None:  # type: ignore[no-untyped-def]
    gaps = sorted(b - a for a, b in zip(stamps, stamps[1:]))
    p95 = gaps[int(len(gaps) * 0.95)]
    # Safety (absolute): the heartbeat, fed once per tick, must never come close to its
    # timeout -> worst gap below HALF the heartbeat timeout. Not scaled by TIME_SCALE.
    assert gaps[-1] < HEARTBEAT_S / 2, f"worst loop gap {gaps[-1]:.3f}s"
    # Stalls (absolute): 95 % of the gaps below a QUARTER of the heartbeat timeout.
    # Windows timers round each 20 ms wait up to 31-47 ms; a full GC over an unfrozen
    # heap (140-170 ms each, see the control experiment) pushes p95 far above this.
    # (A mean ticks/s comparison was dropped on 19 Dec 2026: with Docker/WSL running it
    # varied 12-23 ticks/s between runs even on the older, previously passing commit,
    # i.e. it measured host scheduling, not the loop.)
    assert p95 < HEARTBEAT_S / 4, f"p95 loop gap {p95:.3f}s"
    assert len(stamps) > 20  # the loop really ran
    assert ctrl.max_loop_gap_s < HEARTBEAT_S / 2
    assert not rec.of_type("loop_stall")
    assert not any(e.data.get("reason") == "heartbeat lost" for e in rec.of_type("deterrence_stopped"))


def test_control_loop_keeps_pace_under_cpu_heavy_inference(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """A detector that burns CPU *while holding the GIL* must not starve the loop."""

    def burn(_fid: int):  # type: ignore[no-untyped-def]
        end = time.perf_counter() + 0.15
        x = 0
        while time.perf_counter() < end:
            x += 1  # pure Python: holds the GIL most of the time
        return [det(BOAR)]

    stamps, ctrl, rec = _run_timed(_timing_cfg(tmp_path), ScriptedDetector(burn), 3.0)
    _assert_loop_kept_pace(stamps, ctrl, rec)


def test_full_garbage_collection_does_not_stall_the_loop(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Root cause of the 0.42 s loop gap: a full GC over a large live heap pauses
    every thread (measured 0.48 s gaps with a heap like this one without gc_freeze).
    Controller.run freezes the startup heap, so full collections stay short.

    Full collections are forced here (another thread calls gc.collect()) because
    when the interpreter triggers them on its own is not deterministic.
    """
    import gc

    heap = [{"k": [i, str(i)]} for i in range(1_000_000)]  # long-lived, like loaded models
    stop = threading.Event()
    pauses: list[float] = []

    def collector() -> None:
        while not stop.wait(0.2):
            t0 = time.perf_counter()
            gc.collect()
            pauses.append(time.perf_counter() - t0)

    try:
        stamps, ctrl, rec = _run_timed(
            _timing_cfg(tmp_path), ScriptedDetector(lambda _f: [det(BOAR)]), 3.0,
            before_motion=lambda _c: threading.Thread(target=collector, daemon=True).start())
    finally:
        stop.set()
        gc.unfreeze()
    assert len(heap) == 1_000_000
    assert len(pauses) >= 10
    assert max(pauses) < 0.1, f"full GC took {max(pauses):.3f}s"
    _assert_loop_kept_pace(stamps, ctrl, rec)


def test_without_gc_freeze_full_collections_do_stall(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Control experiment for the test above: proves the scenario is sensitive."""
    import gc

    gc.unfreeze()
    heap = [{"k": [i, str(i)]} for i in range(1_000_000)]
    t0 = time.perf_counter()
    gc.collect()
    unfrozen = time.perf_counter() - t0
    gc.freeze()
    try:
        t0 = time.perf_counter()
        gc.collect()
        frozen = time.perf_counter() - t0
    finally:
        gc.unfreeze()
    assert len(heap) == 1_000_000
    assert unfrozen > 5 * frozen


def test_freeze_startup_heap_freezes_live_objects() -> None:
    import gc

    from core.controller import freeze_startup_heap

    try:
        assert freeze_startup_heap() > 0
        assert gc.get_freeze_count() > 0
    finally:
        gc.unfreeze()


def test_default_config_path_exists() -> None:
    assert DEFAULT_CONFIG_PATH.is_file()
