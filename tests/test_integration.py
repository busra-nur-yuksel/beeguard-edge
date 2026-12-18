"""Real-time integration tests: controller loop + vision worker thread + relay
watchdog thread, with mock camera, simulated detections and mock hardware.

Durations are scaled down so the suite stays fast; the logic is identical.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable

import pytest

from core.controller import Controller, State
from core.events import JsonlRecorder, MemoryRecorder, MultiRecorder
from core.runtime import build_controller
from vision.camera import MockFrameSource
from vision.detector import ScriptedDetector
from vision.worker import VisionWorker

from .helpers import BOAR, HUMAN, TIME_SCALE, det, sim_cfg

FAST = {
    "pir": {"debounce_s": 0.0, "min_event_interval_s": 0.5},
    "relay": {"watchdog_period_s": 0.02, "heartbeat_timeout_s": 0.3},
    "controller": {
        "loop_period_s": 0.02,
        "detecting_timeout_s": 2.0,
        "max_tracking_s": 3.0,
        "target_lost_s": 0.3,
        "cooldown_s": 0.3,
    },
    "vision": {"result_stale_s": 0.3, "startup_grace_s": 0.5},
    "deterrence": {
        "max_session_s": 2.0,
        "species": {
            BOAR: {"allowed": True, "min_confidence": 0.6, "light_s": 1.0, "siren_s": 0.5},
        },
    },
}


def wait_for(predicate: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class LiveSystem:
    def __init__(self, recorder=None) -> None:  # type: ignore[no-untyped-def]
        self.cfg = sim_cfg(**FAST)
        self.scene: list = []
        self.detector = ScriptedDetector(lambda _fid: list(self.scene))
        self.worker = VisionWorker(MockFrameSource(frame_interval_s=0.02), self.detector,
                                   error_backoff_s=0.02)
        self.rec = MemoryRecorder()
        self.ctrl: Controller = build_controller(
            self.cfg, recorder=recorder or self.rec, vision=self.worker
        )
        self.hw = self.ctrl._hw  # noqa: SLF001
        self.thread = threading.Thread(target=self.ctrl.run, daemon=True)

    def out(self, name: str):  # type: ignore[no-untyped-def]
        return self.hw.relays._outputs[name]  # noqa: SLF001

    def outputs_off(self) -> bool:
        return self.out("light").level is True and self.out("siren").level is True

    def start(self) -> None:
        self.thread.start()
        assert wait_for(lambda: self.ctrl.state is State.IDLE)

    def motion(self) -> None:
        pin = self.hw.pir._input  # noqa: SLF001
        pin.set_level(True)
        time.sleep(0.1)
        pin.set_level(False)

    def stop(self, timeout: float = 5.0) -> None:
        self.ctrl.request_stop()
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "controller did not shut down"


@pytest.fixture
def system():  # type: ignore[no-untyped-def]
    s = LiveSystem()
    yield s
    s.detector.block.set()
    if s.thread.is_alive():
        s.stop()


def test_end_to_end_deterrence_cycle(tmp_path) -> None:  # type: ignore[no-untyped-def]
    mem = MemoryRecorder()
    s = LiveSystem(recorder=MultiRecorder(mem, JsonlRecorder(tmp_path)))
    s.scene = [det(BOAR)]
    s.start()
    try:
        s.motion()
        assert wait_for(lambda: s.ctrl.state is State.DETERRENCE)
        assert s.out("light").level is False
        assert wait_for(lambda: s.ctrl.state is State.COOLDOWN, timeout=4.0 * TIME_SCALE)
        assert s.outputs_off()
        assert wait_for(lambda: s.ctrl.state is State.IDLE)
    finally:
        s.stop()
    assert s.ctrl.state is State.SHUTDOWN and s.outputs_off()
    lines = [json.loads(l) for f in tmp_path.glob("*.jsonl") for l in f.read_text("utf-8").splitlines()]
    types = [l["type"] for l in lines]
    for t in ("startup", "motion", "target_confirmed", "deterrence_started",
              "deterrence_stopped", "shutdown"):
        assert t in types, t
    assert types == mem.types()


def test_no_detection_means_no_deterrence(system) -> None:  # type: ignore[no-untyped-def]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETECTING)
    time.sleep(0.5)
    assert all(level is True for n in ("light", "siren") for level in system.out(n).history)


def test_hung_inference_does_not_block_loop_and_switches_off(system) -> None:  # type: ignore[no-untyped-def]
    system.scene = [det(BOAR)]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETERRENCE)
    system.detector.block.clear()  # YOLO hangs from now on
    hung_at, ticks_at = time.monotonic(), system.ctrl.ticks
    assert wait_for(system.outputs_off, timeout=1.5 * TIME_SCALE)
    assert time.monotonic() - hung_at < 1.0 * TIME_SCALE  # result_stale_s = 0.3 + margin
    assert system.ctrl.state is State.COOLDOWN
    time.sleep(0.2)
    assert system.ctrl.ticks > ticks_at + 5  # loop kept running while vision hung
    system.stop()
    assert system.outputs_off()


def test_camera_failure_during_deterrence_switches_off(system) -> None:  # type: ignore[no-untyped-def]
    system.scene = [det(BOAR)]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETERRENCE)
    system.worker._source.fail_reads = True  # noqa: SLF001
    assert wait_for(system.outputs_off, timeout=1.5 * TIME_SCALE)
    assert system.rec.of_type("vision_error")


def test_human_appearing_switches_off_quickly(system) -> None:  # type: ignore[no-untyped-def]
    system.scene = [det(BOAR)]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETERRENCE)
    appeared = time.monotonic()
    system.scene = [det(BOAR), det(HUMAN, 0.5)]
    assert wait_for(system.outputs_off, timeout=1.0 * TIME_SCALE)
    assert time.monotonic() - appeared < 0.5 * TIME_SCALE
    assert system.ctrl.state is State.COOLDOWN


def test_stalled_control_loop_is_caught_by_relay_heartbeat(system, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    run_freely = threading.Event()
    run_freely.set()
    original = system.hw.pan_tilt.update

    def maybe_stall() -> bool:
        run_freely.wait()
        return original()

    monkeypatch.setattr(system.hw.pan_tilt, "update", maybe_stall)
    system.scene = [det(BOAR)]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETERRENCE)
    run_freely.clear()  # controller loop is now stuck inside tick()
    stalled_at = time.monotonic()
    assert wait_for(system.outputs_off, timeout=1.5 * TIME_SCALE)
    assert time.monotonic() - stalled_at < 0.8 * TIME_SCALE  # heartbeat_timeout_s = 0.3 + watchdog period
    run_freely.set()
    system.stop()


def test_stop_request_during_deterrence_shuts_down_safely(system) -> None:  # type: ignore[no-untyped-def]
    system.scene = [det(BOAR)]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETERRENCE)
    system.stop()
    assert system.ctrl.state is State.SHUTDOWN
    assert system.outputs_off()
    assert system.out("light").closed and system.out("siren").closed
    assert not system.worker.is_alive


def test_shutdown_is_fast_even_with_hung_vision(system) -> None:  # type: ignore[no-untyped-def]
    system.scene = [det(BOAR)]
    system.start()
    system.motion()
    assert wait_for(lambda: system.ctrl.state is State.DETERRENCE)
    system.detector.block.clear()
    t0 = time.monotonic()
    system.ctrl.request_stop()
    # Outputs must be OFF right away; joining the hung vision thread may take its timeout.
    assert wait_for(system.outputs_off, timeout=0.5 * TIME_SCALE)
    assert time.monotonic() - t0 < 0.5 * TIME_SCALE
    system.thread.join(5.0)
    assert not system.thread.is_alive()
