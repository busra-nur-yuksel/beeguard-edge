"""Frame quality gate: invalid, stale, dark, overexposed, flat and blurry frames.

A rejected frame means "the camera works but this image must not be used
for a deterrence decision". Checks run on a small grayscale copy so they
stay cheap on the Pi. OpenCV is used when available; a pure-numpy fallback
keeps the checks testable everywhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from config import QualityConfig

try:  # optional acceleration
    import cv2 as _cv2
except ImportError:  # pragma: no cover - depends on the environment
    _cv2 = None

try:
    import numpy as _np
except ImportError:  # pragma: no cover
    _np = None


@dataclass(frozen=True)
class QualityReport:
    ok: bool
    reasons: tuple[str, ...] = ()
    metrics: dict[str, float] = field(default_factory=dict)


def _to_gray_small(image: Any, width: int) -> Any:
    h, w = image.shape[:2]
    if _cv2 is not None:
        gray = _cv2.cvtColor(image, _cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
        if w > width:
            gray = _cv2.resize(gray, (width, max(1, round(h * width / w))), interpolation=_cv2.INTER_AREA)
        return gray.astype(_np.float32)
    img = image.astype(_np.float32)
    if img.ndim == 3:  # BGR -> luma (ITU-R BT.601)
        img = img[..., 0] * 0.114 + img[..., 1] * 0.587 + img[..., 2] * 0.299
    step = max(1, w // width)
    return img[::step, ::step]


def _laplacian_var(gray: Any) -> float:
    if _cv2 is not None:
        return float(_cv2.Laplacian(gray, _cv2.CV_32F).var())
    lap = (
        -4 * gray[1:-1, 1:-1]
        + gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:]
    )
    return float(lap.var())


class FrameQualityChecker:
    def __init__(self, cfg: QualityConfig, expected_size: tuple[int, int] | None = None) -> None:
        self._cfg = cfg
        self._expected = expected_size  # (width, height) or None

    def check(self, image: Any, age_s: float) -> QualityReport:
        cfg = self._cfg
        if age_s > cfg.max_frame_age_s:
            return QualityReport(False, ("stale",), {"age_s": round(age_s, 3)})
        if _np is None or not isinstance(image, _np.ndarray):
            return QualityReport(False, ("invalid:not_an_image",))
        if image.dtype != _np.uint8 or image.ndim not in (2, 3) or image.size == 0:
            return QualityReport(False, ("invalid:format",), {"ndim": float(image.ndim)})
        if image.ndim == 3 and image.shape[2] != 3:
            return QualityReport(False, ("invalid:channels",))
        h, w = image.shape[:2]
        if h < 32 or w < 32:
            return QualityReport(False, ("invalid:too_small",))
        if self._expected is not None and (w, h) != self._expected:
            return QualityReport(False, ("invalid:size",), {"width": float(w), "height": float(h)})

        gray = _to_gray_small(image, cfg.analysis_width)
        mean = float(gray.mean())
        std = float(gray.std())
        metrics = {"mean_luma": round(mean, 2), "luma_std": round(std, 2)}
        reasons: list[str] = []
        if mean < cfg.min_mean_luma:
            reasons.append("dark")
        elif mean > cfg.max_mean_luma:
            reasons.append("overexposed")
        if std < cfg.min_luma_std:
            reasons.append("flat")
        else:
            lap = _laplacian_var(gray)
            metrics["laplacian_var"] = round(lap, 2)
            if lap < cfg.min_laplacian_var:
                reasons.append("blurry")
        return QualityReport(not reasons, tuple(reasons), metrics)
