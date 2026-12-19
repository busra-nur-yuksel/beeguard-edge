"""Bounded pre-event ring buffer of JPEG-compressed frames.

Memory is capped twice: by frame count (``pre_s * fps`` plus margin) and by total
bytes (``buffer_max_mb``); the oldest frames are evicted first. At 640x480 a
JPEG (quality 80) is typically 30-60 kB, so 5 s at 10 fps needs about 2-3 MB;
uncompressed BGR frames would need 921 600 B each (46 MB for 50 frames).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


@dataclass(frozen=True)
class BufferedFrame:
    frame_id: int
    captured_at: float  # monotonic
    wall_time: float
    jpeg: bytes
    width: int
    height: int
    sharpness: float
    labels: frozenset[str] = field(default_factory=frozenset)
    has_human: bool = False


class FrameRing:
    def __init__(self, max_frames: int, max_bytes: int) -> None:
        if max_frames < 1 or max_bytes < 1:
            raise ValueError("ring buffer limits must be positive")
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self._frames: deque[BufferedFrame] = deque()
        self.bytes = 0
        self.evicted = 0

    def push(self, frame: BufferedFrame) -> None:
        if len(frame.jpeg) > self.max_bytes:
            self.evicted += 1  # a single frame larger than the whole budget is not kept
            return
        self._frames.append(frame)
        self.bytes += len(frame.jpeg)
        while len(self._frames) > self.max_frames or self.bytes > self.max_bytes:
            old = self._frames.popleft()
            self.bytes -= len(old.jpeg)
            self.evicted += 1

    def since(self, t: float) -> list[BufferedFrame]:
        return [f for f in self._frames if f.captured_at >= t]

    def clear(self) -> None:
        self._frames.clear()
        self.bytes = 0

    def __len__(self) -> int:
        return len(self._frames)
