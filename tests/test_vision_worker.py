"""Vision worker: background capture/inference must never block its caller."""

from __future__ import annotations

import time

from vision.camera import MockFrameSource
from vision.detector import ScriptedDetector
from vision.worker import VisionWorker

from .helpers import BOAR, det


def wait_for(predicate, timeout: float = 2.0) -> bool:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_step_publishes_only_while_active() -> None:
    worker = VisionWorker(MockFrameSource(), ScriptedDetector([[det(BOAR)]]))
    worker.step()
    assert worker.latest() is None
    worker.set_active(True)
    r = worker.step()
    assert worker.latest() is r and r.ok and r.detections[0].label == BOAR
    worker.set_active(False)
    assert worker.latest() is None


def test_failures_produce_not_ok_results() -> None:
    source = MockFrameSource()
    worker = VisionWorker(source, ScriptedDetector(), error_backoff_s=0.0)
    worker.set_active(True)
    source.fail_reads = True
    r = worker.step()
    assert not r.ok and "frame start timeout" in (r.error or "")
    detector = ScriptedDetector()
    detector.fail = True
    worker2 = VisionWorker(MockFrameSource(), detector, error_backoff_s=0.0)
    worker2.set_active(True)
    assert not worker2.step().ok
    assert worker2.errors == 1


def test_thread_produces_results_and_survives_errors() -> None:
    source = MockFrameSource(frame_interval_s=0.01)
    worker = VisionWorker(source, ScriptedDetector([[det(BOAR)]]), error_backoff_s=0.01)
    worker.start()
    try:
        assert worker.health().ok
        worker.set_active(True)
        assert wait_for(lambda: worker.latest() is not None and worker.latest().ok)  # type: ignore[union-attr]
        source.fail_reads = True
        assert wait_for(lambda: worker.latest() is not None and not worker.latest().ok)  # type: ignore[union-attr]
        source.fail_reads = False
        assert wait_for(lambda: worker.latest() is not None and worker.latest().ok)  # type: ignore[union-attr]
        assert worker.health().ok
    finally:
        worker.stop()
    assert not worker.health().ok


def test_latest_does_not_block_while_inference_hangs() -> None:
    detector = ScriptedDetector([[det(BOAR)]])
    detector.block.clear()  # inference hangs
    worker = VisionWorker(MockFrameSource(), detector)
    worker.start()
    worker.set_active(True)
    try:
        t0 = time.monotonic()
        for _ in range(1000):
            assert worker.latest() is None
        assert time.monotonic() - t0 < 0.5
    finally:
        t0 = time.monotonic()
        worker.stop(timeout_s=0.3)  # returns despite the hung thread
        assert time.monotonic() - t0 < 1.0
        detector.block.set()


def test_result_of_previous_activation_is_discarded() -> None:
    import threading

    detector = ScriptedDetector([[det(BOAR)]])
    worker = VisionWorker(MockFrameSource(), detector)
    worker.set_active(True)  # epoch 1
    detector.block.clear()
    t = threading.Thread(target=worker.step)
    t.start()
    time.sleep(0.05)  # step() has captured epoch 1 and hangs inside detect()
    worker.set_active(False)
    worker.set_active(True)  # epoch 2
    detector.block.set()
    t.join(timeout=2)
    assert worker.frames_processed == 1
    assert worker.latest() is None  # epoch-1 result was not published
    r = worker.step()
    assert worker.latest() is r
