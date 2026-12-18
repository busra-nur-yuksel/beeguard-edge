"""Data types exchanged between the vision pipeline and the controller."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Detection:
    """One object detection.

    ``label`` is the BeeGuard label used by the policy (e.g. ``wild_boar``,
    ``person``). ``bbox`` is normalized (x1, y1, x2, y2) in 0..1, origin
    top-left, so it is independent of the camera resolution.
    """

    label: str
    confidence: float
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    class_id: int = -1
    """Class id in the producing model (-1 = not from a model)."""
    raw_label: str = ""
    """Class name as stored in the model file (e.g. ``Boar``)."""
    source: str = ""
    """Producing detector, e.g. ``wildlife`` or ``human``."""

    @property
    def center(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bbox
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


@dataclass(frozen=True)
class Frame:
    frame_id: int
    captured_at: float
    """Monotonic capture time (seconds); used for all timing decisions."""
    data: Any = None
    """Image as a BGR uint8 numpy array (H, W, 3); None for empty mock frames."""
    wall_time: float = 0.0
    """Wall-clock capture time (UNIX seconds) for logs only."""
    source: str = ""


@dataclass(frozen=True)
class DetectorOutput:
    """What a detector returns for one frame."""

    detections: tuple[Detection, ...] = ()
    human_checked: bool = False
    """True if a human detector actually ran on this frame."""
    timings: dict[str, float] = field(default_factory=dict)
    """Seconds per stage, e.g. {"wildlife": 0.05, "human": 0.04}."""


@dataclass(frozen=True)
class VisionResult:
    """Outcome of processing one frame.

    * ``ok=True``: usable frame, detections are meaningful.
    * ``ok=False`` and ``rejected`` non-empty: the camera works but the frame
      is unusable (dark, blurry, stale, ...). Never used for deterrence.
    * ``ok=False`` and ``error`` set: capture or inference failed.
    """

    frame_id: int
    captured_at: float
    completed_at: float
    ok: bool
    detections: tuple[Detection, ...] = field(default_factory=tuple)
    error: str | None = None
    rejected: tuple[str, ...] = ()
    human_checked: bool = False
    wall_time: float = 0.0
    timings: dict[str, float] = field(default_factory=dict)
    quality: dict[str, float] = field(default_factory=dict)

    @property
    def latency_s(self) -> float:
        return self.completed_at - self.captured_at

    @property
    def camera_alive(self) -> bool:
        """A frame was captured (even if it was rejected as unusable)."""
        return self.ok or (bool(self.rejected) and self.error is None)
