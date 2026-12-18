"""Real inference with the actual model files (Windows CPU is fine).

Skipped automatically if Ultralytics or the model files are missing (they
are not in Git). These tests check *integration* (class tables, output
format, pipeline), not detection quality: see tools/evaluate.py and the
Stage 3 report for that, with its caveats.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pytest

from config import load_config, resolve_path
from core.controller import State
from core.events import MemoryRecorder
from core.runtime import build_controller, make_detector, make_vision
from vision.camera import ImageFolderSource, read_image
from vision.types import Frame

from .conftest import ROOT

pytest.importorskip("ultralytics")
pytestmark = pytest.mark.model

WILDLIFE = ROOT / "configs" / "wildlife.toml"
BEAR_TEST = Path("E:/bear_project1/Bear-Detection-1/test/images")


@pytest.fixture(scope="module")
def cfg():  # type: ignore[no-untyped-def]
    cfg = load_config(WILDLIFE)
    for p in (cfg.vision.wildlife_model.path, cfg.vision.human_model.path):
        if not resolve_path(p).is_file():
            pytest.skip(f"model file missing: {p}")
    return cfg


@pytest.fixture(scope="module")
def detector(cfg):  # type: ignore[no-untyped-def]
    return make_detector(cfg)


def test_real_model_class_tables(detector) -> None:  # type: ignore[no-untyped-def]
    labels = detector._wildlife.labels  # noqa: SLF001
    assert labels == {0: "badger", 1: "bear", 2: "wild_boar", 3: "hedgehog", 4: "marten"}
    assert detector._human is not None  # noqa: SLF001


def test_real_inference_output_format(detector) -> None:  # type: ignore[no-untyped-def]
    image = np.random.default_rng(0).integers(0, 255, (616, 820, 3), dtype=np.uint8)
    out = detector.detect(Frame(1, time.monotonic(), image))
    assert out.human_checked is True
    assert set(out.timings) == {"wildlife", "human"}
    allowed = {"badger", "bear", "wild_boar", "hedgehog", "marten", "person"}
    for d in out.detections:
        assert d.label in allowed and 0.0 <= d.confidence <= 1.0
        assert all(0.0 <= v <= 1.0 for v in d.bbox) and d.bbox[0] <= d.bbox[2] and d.bbox[1] <= d.bbox[3]


@pytest.mark.skipif(not BEAR_TEST.is_dir(), reason="dataset images not available")
def test_real_inference_on_dataset_image(detector) -> None:  # type: ignore[no-untyped-def]
    path = sorted(BEAR_TEST.iterdir())[0]
    image = read_image(path)
    out = detector.detect(Frame(1, time.monotonic(), image))
    for d in out.detections:  # format only; detection quality is evaluated separately
        assert d.source in ("wildlife", "human") and d.raw_label


@pytest.mark.skipif(not BEAR_TEST.is_dir(), reason="dataset images not available")
def test_full_pipeline_with_real_models_and_images(cfg) -> None:  # type: ignore[no-untyped-def]
    """Controller + worker + real models on real images; mock hardware, no deterrence."""
    from config import deep_merge, parse_config
    import tomllib

    raw = tomllib.loads((ROOT / "configs" / "default.toml").read_text(encoding="utf-8"))
    raw = deep_merge(raw, tomllib.loads(WILDLIFE.read_text(encoding="utf-8")))
    raw = deep_merge(raw, {"pir": {"warmup_s": 0.0, "debounce_s": 0.0},
                           "vision": {"result_stale_s": 120.0, "startup_grace_s": 120.0,
                                      "quality": {"max_frame_age_s": 120.0}},
                           # max_detecting_s added with the audit fix O3 (must be >= timeout)
                           "controller": {"detecting_timeout_s": 300.0, "max_detecting_s": 300.0}})
    cfg = parse_config(raw)
    source = ImageFolderSource(BEAR_TEST, loop=True, interval_s=0.0)
    vision = make_vision(cfg, source=source)
    rec = MemoryRecorder()
    ctrl = build_controller(cfg, recorder=rec, vision=vision)
    ctrl.start()
    try:
        ctrl._hw.pir._input.set_level(True)  # noqa: SLF001 - simulated PIR
        # Generous bound: inference speed depends on the machine and its load.
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and vision.frames_processed < 2:
            ctrl.tick()
            time.sleep(0.02)
        assert vision.frames_processed >= 2
        assert ctrl.state is not State.FAULT
        latest = vision.latest()
        assert latest is not None and latest.ok and latest.human_checked
        assert not any(level is False for o in ctrl._hw.relays._outputs.values() for level in o.history)  # noqa: SLF001
    finally:
        ctrl.shutdown("test end")
