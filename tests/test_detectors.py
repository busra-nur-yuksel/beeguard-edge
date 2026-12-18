"""YOLO detector adapters against fake Ultralytics models (no torch needed)."""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from config import HumanModelConfig, load_config
from vision.detector import (
    DetectorError,
    SafetyDetector,
    YoloHumanDetector,
    YoloWildlifeDetector,
    load_yolo,
)
from vision.types import Frame

from .conftest import ROOT

WILDLIFE_NAMES = {0: "Badger", 1: "Bear", 2: "Boar", 3: "Hedgehog", 4: "Marten"}
IMAGE = np.zeros((480, 640, 3), np.uint8)


class _T(list):  # minimal tensor stand-in
    def tolist(self) -> list:
        return list(self)


class FakeBoxes:
    def __init__(self, rows: list[tuple[tuple[float, float, float, float], float, int]]) -> None:
        self.xyxyn = _T(r[0] for r in rows)
        self.conf = _T(r[1] for r in rows)
        self.cls = _T(float(r[2]) for r in rows)

    def __len__(self) -> int:
        return len(self.conf)


class FakeModel:
    def __init__(self, names, rows=()) -> None:  # type: ignore[no-untyped-def]
        self.names = names
        self.rows = list(rows)
        self.calls: list[dict] = []

    def predict(self, image, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(kwargs)
        rows = self.rows
        if "classes" in kwargs and kwargs["classes"] is not None:
            rows = [r for r in rows if r[2] in kwargs["classes"]]
        return [type("R", (), {"boxes": FakeBoxes(rows)})()]


@pytest.fixture(scope="module")
def cfg():  # type: ignore[no-untyped-def]
    return load_config(ROOT / "configs" / "wildlife.toml")


def wildlife(cfg, rows=(), names=WILDLIFE_NAMES):  # type: ignore[no-untyped-def]
    model = FakeModel(names, rows)
    return YoloWildlifeDetector(cfg.vision.wildlife_model, Path("w.pt"), model=model), model


def human(cfg, rows=(), names=None):  # type: ignore[no-untyped-def]
    model = FakeModel(names or {0: "person", 1: "bicycle", 16: "dog"}, rows)
    return YoloHumanDetector(cfg.vision.human_model, Path("h.pt"), model=model), model


def frame(fid: int = 1, data=IMAGE) -> Frame:  # type: ignore[no-untyped-def]
    return Frame(fid, 0.0, data)


def test_wildlife_maps_classes_to_beeguard_labels(cfg) -> None:  # type: ignore[no-untyped-def]
    det, model = wildlife(cfg, [((0.1, 0.2, 0.3, 0.4), 0.9, 2), ((-0.1, 0.0, 1.2, 0.5), 0.7, 1)])
    out = det.detect(frame())
    assert [d.label for d in out.detections] == ["wild_boar", "bear"]
    boar = out.detections[0]
    assert (boar.class_id, boar.raw_label, boar.source) == (2, "Boar", "wildlife")
    assert boar.bbox == pytest.approx((0.1, 0.2, 0.3, 0.4))
    assert out.detections[1].bbox == (0.0, 0.0, 1.0, 0.5)  # clamped to the image
    assert out.human_checked is False and "wildlife" in out.timings
    call = model.calls[0]
    assert (call["imgsz"], call["conf"], call["device"], call["verbose"]) == (640, 0.25, "cpu", False)


@pytest.mark.parametrize(
    "names",
    [
        {0: "Bear", 1: "Badger", 2: "Boar", 3: "Hedgehog", 4: "Marten"},  # swapped ids
        {0: "Badger", 1: "Bear", 2: "Boar", 3: "Hedgehog"},  # missing class
        {0: "Badger", 1: "Bear", 2: "Boar", 3: "Hedgehog", 4: "Marten", 5: "Person"},
        ["Badger", "Bear", "Pig", "Hedgehog", "Marten"],  # renamed
    ],
)
def test_wildlife_refuses_unexpected_class_table(cfg, names) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(DetectorError, match="do not match"):
        wildlife(cfg, names=names)


def test_wildlife_requires_an_image(cfg) -> None:  # type: ignore[no-untyped-def]
    det, _ = wildlife(cfg)
    with pytest.raises(DetectorError, match="no image"):
        det.detect(frame(data=None))


def test_wildlife_inference_errors_are_wrapped(cfg) -> None:  # type: ignore[no-untyped-def]
    det, model = wildlife(cfg)
    model.predict = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    with pytest.raises(DetectorError, match="wildlife inference failed"):
        det.infer(IMAGE)


def test_human_detector_keeps_only_persons(cfg) -> None:  # type: ignore[no-untyped-def]
    det, model = human(cfg, [((0.0, 0.0, 0.5, 0.5), 0.8, 0), ((0.5, 0.5, 1.0, 1.0), 0.9, 16)])
    out = det.infer(IMAGE)
    assert [(d.label, d.source, d.raw_label) for d in out] == [("person", "human", "person")]
    assert model.calls[0]["classes"] == [0]


def test_human_detector_verifies_person_class(cfg) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(DetectorError, match="expected 'person'"):
        human(cfg, names={0: "Badger", 1: "Bear"})


def test_safety_detector_always_checks_humans(cfg) -> None:  # type: ignore[no-untyped-def]
    w, _ = wildlife(cfg)
    h, hmodel = human(cfg, [((0.0, 0.0, 0.5, 0.5), 0.8, 0)])
    out = SafetyDetector(w, h, mode="always").detect(frame())
    assert out.human_checked and [d.label for d in out.detections] == ["person"]
    assert set(out.timings) == {"wildlife", "human"}
    assert len(hmodel.calls) == 1


def test_safety_detector_gated_mode(cfg, clock) -> None:  # type: ignore[no-untyped-def]
    w, wmodel = wildlife(cfg)
    h, hmodel = human(cfg)
    det = SafetyDetector(w, h, mode="gated", gate_hold_s=2.0, clock=clock)
    assert det.detect(frame()).human_checked is False  # nothing to deter -> skip
    wmodel.rows = [((0.1, 0.1, 0.2, 0.2), 0.9, 1)]
    assert det.detect(frame()).human_checked is True
    wmodel.rows = []
    clock.advance(1.5)
    assert det.detect(frame()).human_checked is True  # still within the hold window
    clock.advance(1.0)
    assert det.detect(frame()).human_checked is False
    assert len(hmodel.calls) == 2


def test_safety_detector_without_human_model(cfg) -> None:  # type: ignore[no-untyped-def]
    w, _ = wildlife(cfg, [((0.1, 0.1, 0.2, 0.2), 0.9, 1)])
    assert SafetyDetector(w, None).detect(frame()).human_checked is False


def test_load_yolo_errors(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(DetectorError, match="not found"):
        load_yolo(tmp_path / "missing.pt")
    weights = tmp_path / "m.pt"
    weights.write_bytes(b"x")
    monkeypatch.setitem(sys.modules, "ultralytics", None)
    with pytest.raises(DetectorError, match="ultralytics is not installed"):
        load_yolo(weights)


def test_human_config_dataclass_defaults() -> None:
    h = replace(HumanModelConfig(), enabled=True, path="x.pt")
    assert h.person_class_id == 0 and h.mode == "always"
