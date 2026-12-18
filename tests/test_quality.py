from __future__ import annotations

import numpy as np
import pytest

from config import QualityConfig
from vision import quality as quality_mod
from vision.quality import FrameQualityChecker

CFG = QualityConfig()


def textured(h: int = 480, w: int = 640, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(30, 220, (h, w, 3), dtype=np.uint8)


def smooth(h: int = 480, w: int = 640) -> np.ndarray:
    gradient = np.linspace(60, 180, w, dtype=np.float32)
    return np.repeat(np.tile(gradient, (h, 1))[..., None], 3, axis=2).astype(np.uint8)


@pytest.fixture(params=["opencv", "numpy"])
def checker(request, monkeypatch):  # type: ignore[no-untyped-def]
    if request.param == "numpy":
        monkeypatch.setattr(quality_mod, "_cv2", None)
    elif quality_mod._cv2 is None:  # noqa: SLF001
        pytest.skip("OpenCV not installed")
    return FrameQualityChecker(CFG)


def test_textured_frame_passes(checker) -> None:  # type: ignore[no-untyped-def]
    report = checker.check(textured(), age_s=0.0)
    assert report.ok, report
    assert {"mean_luma", "luma_std", "laplacian_var"} <= set(report.metrics)


@pytest.mark.parametrize(
    "image, reasons",
    [
        (np.zeros((480, 640, 3), np.uint8), {"dark", "flat"}),
        (np.full((480, 640, 3), 255, np.uint8), {"overexposed", "flat"}),
        (np.full((480, 640, 3), 128, np.uint8), {"flat"}),
        (smooth(), {"blurry"}),
        ((textured() * 0.08).astype(np.uint8), {"dark"}),
    ],
    ids=["black", "white", "uniform", "blurry", "dark_textured"],
)
def test_bad_frames_rejected(checker, image, reasons) -> None:  # type: ignore[no-untyped-def]
    report = checker.check(image, age_s=0.0)
    assert not report.ok
    assert reasons <= set(report.reasons), report


def test_stale_frame_rejected_before_analysis(checker) -> None:  # type: ignore[no-untyped-def]
    report = checker.check(textured(), age_s=CFG.max_frame_age_s + 0.01)
    assert report.reasons == ("stale",)


@pytest.mark.parametrize(
    "image, reason",
    [
        (None, "invalid:not_an_image"),
        (np.zeros((480, 640, 3), np.float32), "invalid:format"),
        (np.zeros((480, 640, 4), np.uint8), "invalid:channels"),
        (np.zeros((10, 10, 3), np.uint8), "invalid:too_small"),
        (np.zeros((0, 0, 3), np.uint8), "invalid:format"),
    ],
)
def test_invalid_frames_rejected(checker, image, reason) -> None:  # type: ignore[no-untyped-def]
    assert checker.check(image, age_s=0.0).reasons == (reason,)


def test_unexpected_size_rejected() -> None:
    checker = FrameQualityChecker(CFG, expected_size=(820, 616))
    assert checker.check(textured(), 0.0).reasons == ("invalid:size",)
    assert checker.check(textured(616, 820), 0.0).ok


def test_grayscale_frames_supported(checker) -> None:  # type: ignore[no-untyped-def]
    assert checker.check(textured()[..., 0].copy(), 0.0).ok
