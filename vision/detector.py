"""Object detectors. The YOLO adapter (Stage 3) implements :class:`Detector`;
Stage 2 provides a no-op detector and a scripted one for simulation."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Sequence
from typing import Protocol

from vision.types import Detection, Frame


class DetectorError(RuntimeError):
    """Inference failed."""


class Detector(Protocol):
    def detect(self, frame: Frame) -> Sequence[Detection]: ...


class NullDetector:
    """Never detects anything (default mock pipeline: no deterrence possible)."""

    def detect(self, frame: Frame) -> Sequence[Detection]:
        return ()


class ScriptedDetector:
    """Returns pre-defined detections for simulation and tests.

    ``script`` is either a sequence (one entry per frame; the last entry
    repeats) or a callable ``frame_id -> detections``. ``block`` can be set
    to make inference hang, simulating a stuck model.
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
