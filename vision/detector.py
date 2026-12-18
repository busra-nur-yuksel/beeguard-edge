"""Object detectors.

* :class:`NullDetector` / :class:`ScriptedDetector` - simulation and tests.
* :class:`YoloWildlifeDetector` - the custom 5-class YOLO11n model.
* :class:`YoloHumanDetector` - COCO YOLO11n, ``person`` only (safety check;
  the wildlife model has no person class).
* :class:`SafetyDetector` - runs both on the same frame and reports whether
  the human check actually ran.

Both YOLO detectors verify the model's class table when loading and refuse
to start on any mismatch, so a swapped or retrained model file cannot
silently change what a label means.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

from config import HumanModelConfig, ModelConfig
from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.types import Detection, DetectorOutput, Frame

log = logging.getLogger(__name__)


class DetectorError(RuntimeError):
    """Model loading or inference failed."""


class Detector(Protocol):
    def detect(self, frame: Frame) -> Sequence[Detection] | DetectorOutput: ...


class NullDetector:
    """Never detects anything (default mock pipeline: no deterrence possible)."""

    def detect(self, frame: Frame) -> Sequence[Detection]:
        return ()


class ScriptedDetector:
    """Returns pre-defined detections for simulation and tests.

    ``script`` is either a sequence (one entry per frame; the last entry
    repeats) or a callable ``frame_id -> detections``. ``block`` can be
    cleared to make inference hang, simulating a stuck model.
    """

    def __init__(
        self,
        script: Sequence[Iterable[Detection]] | Callable[[int], Iterable[Detection]] = (),
    ) -> None:
        self._script = script
        self._calls = 0
        self.block = threading.Event()
        self.block.set()  # set = not blocked
        self.fail = False

    @property
    def calls(self) -> int:
        return self._calls

    def detect(self, frame: Frame) -> Sequence[Detection]:
        self.block.wait()
        self._calls += 1
        if self.fail:
            raise DetectorError("simulated inference failure")
        if callable(self._script):
            return tuple(self._script(frame.frame_id))
        if not self._script:
            return ()
        index = min(self._calls - 1, len(self._script) - 1)
        return tuple(self._script[index])


# ---------------------------------------------------------------------------
# Ultralytics YOLO
# ---------------------------------------------------------------------------


def load_yolo(path: str | Path) -> Any:
    """Load an Ultralytics model (lazy import; raises DetectorError)."""
    p = Path(path)
    if not p.is_file():
        raise DetectorError(f"model file not found: {p}")
    try:
        from ultralytics import YOLO
    except ImportError as exc:
        raise DetectorError("ultralytics is not installed") from exc
    try:
        return YOLO(str(p), task="detect")
    except Exception as exc:
        raise DetectorError(f"cannot load model {p.name}: {exc}") from exc


def set_inference_threads(threads: int) -> None:
    """Limit torch CPU threads (0 = leave the library default)."""
    if threads <= 0:
        return
    try:
        import torch
    except ImportError:
        return
    torch.set_num_threads(threads)


def model_class_names(model: Any) -> dict[int, str]:
    names = getattr(model, "names", None)
    if isinstance(names, (list, tuple)):
        names = dict(enumerate(names))
    if not isinstance(names, dict):
        raise DetectorError("model has no class name table")
    return {int(k): str(v) for k, v in names.items()}


def _boxes_to_detections(
    result: Any, keep: Callable[[int], str | None], raw_names: dict[int, str], source: str
) -> list[Detection]:
    """Convert one Ultralytics result to Detections (normalized xyxy)."""
    boxes = result.boxes
    if boxes is None or len(boxes) == 0:
        return []
    xyxyn = boxes.xyxyn.tolist()
    confs = boxes.conf.tolist()
    classes = boxes.cls.tolist()
    out: list[Detection] = []
    for (x1, y1, x2, y2), conf, cls in zip(xyxyn, confs, classes):
        cid = int(cls)
        label = keep(cid)
        if label is None:
            continue
        bbox = tuple(min(1.0, max(0.0, float(v))) for v in (x1, y1, x2, y2))
        out.append(Detection(label, float(conf), bbox, cid, raw_names.get(cid, ""), source))  # type: ignore[arg-type]
    return out


class YoloWildlifeDetector:
    def __init__(self, cfg: ModelConfig, model_path: Path, *, model: Any = None) -> None:
        self._cfg = cfg
        self._model = model if model is not None else load_yolo(model_path)
        names = model_class_names(self._model)
        if names != cfg.expected_classes:
            raise DetectorError(
                f"wildlife model classes {names} do not match expected_classes {cfg.expected_classes}"
            )
        self._names = names
        self._labels = {cid: cfg.label_map[name] for cid, name in names.items()}
        log.info("wildlife model %s loaded: %s", model_path.name, self._labels)

    @property
    def labels(self) -> dict[int, str]:
        return dict(self._labels)

    def warmup(self) -> float:
        """One dummy inference (the first call is much slower). Returns seconds."""
        return _warmup(self.infer, self._cfg.imgsz)

    def infer(self, image: Any) -> list[Detection]:
        try:
            results = self._model.predict(
                image,
                imgsz=self._cfg.imgsz,
                conf=self._cfg.conf,
                iou=self._cfg.iou,
                max_det=self._cfg.max_det,
                device=self._cfg.device,
                verbose=False,
            )
        except Exception as exc:
            raise DetectorError(f"wildlife inference failed: {exc}") from exc
        return _boxes_to_detections(results[0], self._labels.get, self._names, "wildlife")

    def detect(self, frame: Frame) -> DetectorOutput:
        if frame.data is None:
            raise DetectorError("frame has no image")
        t0 = time.perf_counter()
        dets = self.infer(frame.data)
        return DetectorOutput(tuple(dets), False, {"wildlife": time.perf_counter() - t0})


class YoloHumanDetector:
    def __init__(self, cfg: HumanModelConfig, model_path: Path, *, model: Any = None) -> None:
        self._cfg = cfg
        self._model = model if model is not None else load_yolo(model_path)
        names = model_class_names(self._model)
        if names.get(cfg.person_class_id) != cfg.person_class_name:
            raise DetectorError(
                f"human model class {cfg.person_class_id} is {names.get(cfg.person_class_id)!r}, "
                f"expected {cfg.person_class_name!r}"
            )
        self._names = names
        log.info("human model %s loaded (class %d = %s)", model_path.name,
                 cfg.person_class_id, cfg.person_class_name)

    def warmup(self) -> float:
        return _warmup(self.infer, self._cfg.imgsz)

    def infer(self, image: Any) -> list[Detection]:
        cfg = self._cfg
        try:
            results = self._model.predict(
                image,
                imgsz=cfg.imgsz,
                conf=cfg.conf,
                iou=cfg.iou,
                max_det=cfg.max_det,
                device=cfg.device,
                classes=[cfg.person_class_id],
                verbose=False,
            )
        except Exception as exc:
            raise DetectorError(f"human inference failed: {exc}") from exc
        pid = cfg.person_class_id
        return _boxes_to_detections(
            results[0], lambda cid: cfg.label if cid == pid else None, self._names, "human"
        )


def _warmup(infer: Callable[[Any], Any], imgsz: int) -> float:
    import numpy as np

    t0 = time.perf_counter()
    infer(np.zeros((imgsz, imgsz, 3), np.uint8))
    return time.perf_counter() - t0


class SafetyDetector:
    """Wildlife model + human safety model on the same frame.

    ``mode = "always"`` runs the human model on every frame.
    ``mode = "gated"`` runs it only while the wildlife model sees something
    (or saw something within ``gate_hold_s``): without an animal there is
    nothing to deter, so the human check cannot change a decision. Every
    result says whether the human check ran (``human_checked``); the
    controller refuses to deter on frames that were not checked.
    """

    def __init__(
        self,
        wildlife: YoloWildlifeDetector,
        human: YoloHumanDetector | None,
        *,
        mode: str = "always",
        gate_hold_s: float = 2.0,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._wildlife = wildlife
        self._human = human
        self._mode = mode
        self._hold = gate_hold_s
        self._clock = clock
        self._last_wildlife_at: float | None = None

    def detect(self, frame: Frame) -> DetectorOutput:
        if frame.data is None:
            raise DetectorError("frame has no image")
        t0 = time.perf_counter()
        animals = self._wildlife.infer(frame.data)
        timings = {"wildlife": time.perf_counter() - t0}
        now = self._clock()
        if animals:
            self._last_wildlife_at = now
        humans: list[Detection] = []
        checked = False
        if self._human is not None and self._should_check_humans(now):
            t1 = time.perf_counter()
            humans = self._human.infer(frame.data)
            timings["human"] = time.perf_counter() - t1
            checked = True
        return DetectorOutput(tuple(animals + humans), checked, timings)

    def _should_check_humans(self, now: float) -> bool:
        if self._mode == "always":
            return True
        return self._last_wildlife_at is not None and now - self._last_wildlife_at <= self._hold
