"""Transient error accounting.

Transient errors (PIR read glitch, camera timeout, refused relay request)
are recovered from automatically, but only a limited number of times: more
than ``max_errors`` inside ``window_s`` escalates to a critical fault that
needs a manual reset.
"""

from __future__ import annotations

from collections import deque

from hardware.interfaces import DEFAULT_CLOCK, Clock


class TransientErrorTracker:
    def __init__(self, max_errors: int, window_s: float, clock: Clock = DEFAULT_CLOCK) -> None:
        self._max = max_errors
        self._window = window_s
        self._clock = clock
        self._times: deque[float] = deque()
        self.total = 0

    def add(self) -> bool:
        """Register one error. Returns True if the limit is now exceeded."""
        now = self._clock()
        self._times.append(now)
        self.total += 1
        self._prune(now)
        return len(self._times) > self._max

    def count(self) -> int:
        self._prune(self._clock())
        return len(self._times)

    def reset(self) -> None:
        self._times.clear()

    def _prune(self, now: float) -> None:
        while self._times and now - self._times[0] > self._window:
            self._times.popleft()
