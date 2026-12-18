"""Data types exchanged between the vision pipeline and the controller."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Detection:
    """One object detection.

    ``label`` is the model's class name (mapped to a policy by the
    controller). ``bbox`` is normalized (x1, y1, x2, y2) in 0..1, origin
    top-left, so it is independent of the camera resolution.
    """

    label: str
    confidence: float
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)

    @property
    def center(self) -> tuple[float, float]:
        x1, y1, x2, y2 = self.bbox
        return ((x1 + x2) / 2.0, (y1 + y2) / 2.0)


@dataclass(frozen=True)
class Frame:
    frame_id: int
    captured_at: float
    """Monotonic capture time (seconds)."""
    data: Any = None
    """Image payload (numpy array in Stage 3; None for mock frames)."""


@dataclass(frozen=True)
class VisionResult:
    """Outcome of processing one frame. ``ok=False`` means unreliable."""

    frame_id: int
    captured_at: float
    completed_at: float
    ok: bool
    detections: tuple[Detection, ...] = field(default_factory=tuple)
    error: str | None = None

    @property
    def latency_s(self) -> float:
        return self.completed_at - self.captured_at
