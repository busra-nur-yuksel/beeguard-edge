"""Structured event log (JSON Lines).

``record()`` never blocks the control loop: the file recorder hands events
to a background writer thread through a bounded queue and counts what it
has to drop. No images are stored; detections are logged as labels,
confidences and boxes only.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from hardware.interfaces import DEFAULT_CLOCK, Clock

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    type: str
    mono: float
    wall: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {"type": self.type, "wall": self.wall, "mono": round(self.mono, 4), **self.data},
            ensure_ascii=False,
            default=str,
        )


class EventRecorder(Protocol):
    def record(self, type: str, **data: Any) -> None: ...

    def close(self) -> None: ...


def _now_wall() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class MemoryRecorder:
    """Keeps events in memory (tests, diagnostics)."""

    def __init__(self, clock: Clock = DEFAULT_CLOCK) -> None:
        self._clock = clock
        self.events: list[Event] = []
        self._lock = threading.Lock()

    def record(self, type: str, **data: Any) -> None:
        with self._lock:
            self.events.append(Event(type, self._clock(), _now_wall(), data))

    def of_type(self, type: str) -> list[Event]:
        with self._lock:
            return [e for e in self.events if e.type == type]

    def types(self) -> list[str]:
        with self._lock:
            return [e.type for e in self.events]

    def close(self) -> None:
        pass


class JsonlRecorder:
    """Appends events to ``<directory>/events-YYYYMMDD.jsonl`` from a writer thread."""

    def __init__(
        self, directory: str | Path, *, max_queue: int = 1000, clock: Clock = DEFAULT_CLOCK
    ) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._queue: queue.Queue[Event | None] = queue.Queue(maxsize=max_queue)
        self.dropped = 0
        self.write_errors = 0
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="event-writer", daemon=True)
        self._thread.start()

    def record(self, type: str, **data: Any) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(Event(type, self._clock(), _now_wall(), data))
        except queue.Full:
            self.dropped += 1

    def _path(self) -> Path:
        return self._dir / f"events-{time.strftime('%Y%m%d')}.jsonl"

    def _run(self) -> None:
        while True:
            event = self._queue.get()
            if event is None:
                return
            try:
                with self._path().open("a", encoding="utf-8") as fh:
                    fh.write(event.to_json() + "\n")
            except OSError:
                self.write_errors += 1
                log.exception("event log write failed")

    def close(self, timeout_s: float = 2.0) -> None:
        if self._closed:
            return
        self._closed = True
        if self.dropped:
            log.warning("event log dropped %d events (writer too slow)", self.dropped)
        try:
            self._queue.put(None, timeout=timeout_s)
        except queue.Full:
            log.error("event log queue full on close; pending events lost")
            return
        self._thread.join(timeout=timeout_s)


class MultiRecorder:
    def __init__(self, *recorders: EventRecorder) -> None:
        self._recorders = recorders

    def record(self, type: str, **data: Any) -> None:
        for r in self._recorders:
            r.record(type, **data)

    def close(self) -> None:
        for r in self._recorders:
            r.close()
