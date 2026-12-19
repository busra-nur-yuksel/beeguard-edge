"""Synthetic camera frames for simulation and tests (no physical camera).

Every frame is stamped "BEEGUARD SIMULASYON" so simulated media can never be
mistaken for field footage. A textured background gives realistic sharpness
values; ``blur=True`` produces frames that the photo selection must reject.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

_TEXTURE: dict[tuple[int, int], Any] = {}


def _texture(width: int, height: int) -> Any:
    key = (width, height)
    if key not in _TEXTURE:
        rng = np.random.default_rng(7)
        noise = rng.integers(60, 200, size=(height // 8, width // 8, 3), dtype=np.uint8)
        _TEXTURE[key] = np.kron(noise, np.ones((8, 8, 1), dtype=np.uint8))[:height, :width]
    return _TEXTURE[key]


def scene(t: float, *, width: int = 640, height: int = 480, label: str = "", blur: bool = False) -> Any:
    import cv2

    img = _texture(width, height).copy()
    x = int((0.3 + 0.2 * np.sin(t)) * width)
    cv2.rectangle(img, (x, height // 3), (x + width // 6, height // 3 + height // 4), (40, 40, 40), -1)
    cv2.putText(img, "BEEGUARD SIMULASYON", (12, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    stamp = time.strftime("%H:%M:%S") + (f"  {label}" if label else "")
    cv2.putText(img, stamp, (12, height - 16), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    if blur:
        img = cv2.GaussianBlur(img, (31, 31), 12)
    return img
