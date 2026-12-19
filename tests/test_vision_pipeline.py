"""Stage 3 pipeline: quality gate in the worker, unusable images and the
human-check requirement in the controller, runtime wiring."""

from __future__ import annotations

import numpy as np
import pytest

from config import QualityConfig, load_config
from core import runtime
from core.controller import State
from vision.camera import ImageFolderSource, MockFrameSource, VideoFileSource
from vision.detector import DetectorError, NullDetector, SafetyDetector
from vision.quality import FrameQualityChecker
from vision.types import DetectorOutput
from vision.worker import VisionWorker

from .conftest import ROOT
from .helpers import BOAR, HUMAN, Harness, det, sim_cfg

WILDLIFE = ROOT / "configs" / "wildlife.toml"


def noise(_fid: int) -> np.ndarray:
    return np.random.default_rng(_fid).integers(30, 220, (480, 640, 3), dtype=np.uint8)


# ---- worker + quality gate ----------------------------------------------------------


def test_worker_rejects_dark_frames_without_running_the_detector(clock) -> None:  # type: ignore[no-untyped-def]
    class CountingDetector(NullDetector):
        calls = 0

        def detect(self, frame):  # type: ignore[no-untyped-def]
            CountingDetector.calls += 1
            return ()

    source = MockFrameSource(image_factory=lambda i: np.zeros((480, 640, 3), np.uint8), clock=clock)
    worker = VisionWorker(source, CountingDetector(), quality=FrameQualityChecker(QualityConfig()), clock=clock)
    worker.set_active(True)
    r = worker.step()
    assert not r.ok and "dark" in r.rejected and r.error is None
    assert r.camera_alive and worker.frames_rejected == 1
    assert CountingDetector.calls == 0


def test_worker_passes_detector_output_through(clock) -> None:  # type: ignore[no-untyped-def]
    class Fake:
        def detect(self, frame):  # type: ignore[no-untyped-def]
            return DetectorOutput((det(BOAR),), human_checked=True, timings={"wildlife": 0.01})

    source = MockFrameSource(image_factory=noise, clock=clock)
    worker = VisionWorker(source, Fake(), quality=FrameQualityChecker(QualityConfig()), clock=clock)
    worker.set_active(True)
    r = worker.step()
    assert r.ok and r.human_checked and r.detections[0].label == BOAR
    assert r.timings == {"wildlife": 0.01} and "mean_luma" in r.quality and r.wall_time > 0


def test_capture_errors_are_not_camera_alive(clock) -> None:  # type: ignore[no-untyped-def]
    source = MockFrameSource(clock=clock)
    worker = VisionWorker(source, NullDetector(), error_backoff_s=0.0, clock=clock)
    worker.set_active(True)
    source.fail_reads = True
    assert worker.step().camera_alive is False


# ---- controller: unusable images ---------------------------------------------------------


def test_unusable_frames_never_confirm_and_are_not_errors(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    for _ in range(30):  # 6 s of dark frames
        h.vision.push(ok=False, rejected=("dark",))
        h.tick(0.2)
    assert h.ctrl.state is State.IDLE  # detecting timeout, not a camera fault
    assert not h.rec.of_type("transient_error")
    assert not h.relay_low_ever()
    assert h.rec.of_type("vision_rejected")[0].data["reasons"] == ["dark"]
    assert len(h.rec.of_type("vision_rejected")) == 1  # edge-triggered


def test_unusable_frames_during_deterrence_switch_off(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    for _ in range(6):
        h.vision.push(ok=False, rejected=("blurry",))
        h.tick(0.2)
    assert h.outputs_off()
    assert h.ctrl.state is State.COOLDOWN
    assert h.rec.of_type("deterrence_stopped")[-1].data["reason"] == "image unusable"
    assert not h.rec.of_type("transient_error")


def test_unusable_frames_during_tracking_return_to_detecting(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    h.to_tracking()
    for _ in range(6):
        h.vision.push(ok=False, rejected=("overexposed",))
        h.tick(0.2)
    assert h.ctrl.state is State.DETECTING


def test_old_images_are_stale_even_if_inference_just_finished(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    for _ in range(6):  # slow inference: results complete now, images are 1.5 s old
        h.vision.push(det(BOAR), age_s=1.5)
        h.tick(0.2)
    assert h.outputs_off()
    assert h.ctrl.state is State.COOLDOWN


# ---- controller: human-check requirement ----------------------------------------------------

HUMAN_MODEL = {"human_model": {"enabled": True, "path": "models/yolo11n.pt"}}


def test_unchecked_frames_never_deter_when_human_model_configured(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(vision=HUMAN_MODEL))
    h.to_tracking()
    h.frames(det(BOAR), n=5)  # human_checked=False
    assert h.ctrl.state is State.TRACKING
    assert not h.relay_low_ever()
    assert "human detector" in h.rec.of_type("deterrence_denied")[-1].data["reason"]


def test_checked_frames_deter(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(vision=HUMAN_MODEL))
    h.motion()
    for _ in range(4):
        h.vision.push(det(BOAR), human_checked=True)
        h.tick(0.2)
    assert h.ctrl.state is State.DETERRENCE


def test_missing_human_check_during_deterrence_switches_off(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(vision=HUMAN_MODEL))
    h.motion()
    for _ in range(4):
        h.vision.push(det(BOAR), human_checked=True)
        h.tick(0.2)
    h.vision.push(det(BOAR), human_checked=False)
    h.tick(0.05)
    assert h.outputs_off()
    assert h.rec.of_type("deterrence_stopped")[-1].data["reason"] == "human check missing"


def test_human_found_by_safety_model_keeps_outputs_off(clock) -> None:  # type: ignore[no-untyped-def]
    # Updated 19 Dec 2026: the boar is still tracked (animal priority), outputs stay off.
    h = Harness(clock, sim_cfg(vision=HUMAN_MODEL))
    h.motion()
    for _ in range(6):
        h.vision.push(det(BOAR), det(HUMAN, 0.3), human_checked=True)
        h.tick(0.2)
    assert h.ctrl.human_present
    assert not h.relay_low_ever()


def test_live_hardware_always_requires_human_check(clock) -> None:  # type: ignore[no-untyped-def]
    from core.controller import Controller

    h = Harness(clock)  # mock backends; only the flag derived from the config is checked
    dry = sim_cfg(system={"mode": "real", "dry_run": True})
    live = sim_cfg(system={"mode": "real", "dry_run": False})
    assert Controller(dry, h.hw, h.vision, h.rec, clock=clock)._require_human_check is False  # noqa: SLF001
    assert Controller(live, h.hw, h.vision, h.rec, clock=clock)._require_human_check is True  # noqa: SLF001


# ---- runtime wiring -----------------------------------------------------------------------------


def test_runtime_builds_sources_from_config(tmp_path) -> None:  # type: ignore[no-untyped-def]
    base = load_config()
    assert isinstance(runtime.make_source(base), MockFrameSource)
    assert runtime.make_quality(base) is None  # mock frames carry no image
    video = load_config(overrides={"vision": {"source": "video", "video": {"path": "x.mp4"}}})
    assert isinstance(runtime.make_source(video), VideoFileSource)
    assert runtime.make_quality(video) is not None
    images = load_config(overrides={"vision": {"source": "images", "images": {"directory": str(tmp_path)}}})
    assert isinstance(runtime.make_source(images), ImageFolderSource)
    assert isinstance(runtime.make_detector(base), NullDetector)


def test_missing_model_fails_before_any_pin_is_claimed(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    cfg = load_config(WILDLIFE, overrides={"vision": {"wildlife_model": {"path": "models/missing.pt"}}})
    called = []
    monkeypatch.setattr(runtime, "build_hardware", lambda *a, **k: called.append(1))
    with pytest.raises(DetectorError, match="not found"):
        runtime.build_controller(cfg)
    assert called == []


def test_runtime_detector_uses_human_mode(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    cfg = load_config(WILDLIFE, overrides={"vision": {"human_model": {"mode": "gated"}}})
    monkeypatch.setattr(runtime, "YoloWildlifeDetector", lambda *a, **k: "W")
    monkeypatch.setattr(runtime, "YoloHumanDetector", lambda *a, **k: "H")
    cfg = load_config(WILDLIFE, overrides={"vision": {"human_model": {"mode": "gated"}, "warmup": False}})
    det = runtime.make_detector(cfg)
    assert isinstance(det, SafetyDetector) and det._mode == "gated"  # noqa: SLF001
