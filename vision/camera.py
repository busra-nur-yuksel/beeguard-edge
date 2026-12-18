"""Frame sources. Stage 2 ships the mock source; Picamera2 and recorded-video
sources implement the same :class:`FrameSource` contract in Stage 3."""

from __future__ import annotations

import threading
from typing import Protocol

from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.types import Frame


class CameraError(RuntimeError):
    """Frame could not be captured (timeout, disconnected sensor, ...)."""


class FrameSource(Protocol):
    def open(self) -> None: ...

    def read(self) -> Frame:
        """Block until the next frame is available. Raises CameraError."""
        ...

    def close(self) -> None: ...


class MockFrameSource:
    """Produces empty frames; failures and delays can be injected."""

    def __init__(self, *, frame_interval_s: float = 0.0, clock: Clock = DEFAULT_CLOCK) -> None:
        self._interval = frame_interval_s
        self._clock = clock
        self._next_id = 0
        self._opened = False
        self._stop = threading.Event()
        self.fail_reads = False
        self.read_count = 0

    def open(self) -> None:
        self._opened = True
        self._stop.clear()

    def read(self) -> Frame:
        if not self._opened:
            raise CameraError("mock camera not open")
        if self._interval > 0:
            self._stop.wait(self._interval)
        if self.fail_reads:
            raise CameraError("simulated frame start timeout")
        self._next_id += 1
        self.read_count += 1
        return Frame(frame_id=self._next_id, captured_at=self._clock())

    def close(self) -> None:
        self._opened = False
        self._stop.set()
