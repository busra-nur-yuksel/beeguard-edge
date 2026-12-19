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
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from hardware.interfaces import DEFAULT_CLOCK, Clock

log = logging.getLogger(__name__)


def read_boot_id() -> str:
    """Linux boot id (changes on every boot).

    Elsewhere (Windows development) the system boot time, so that separate
    processes - controller and cloud bridge - agree on "same boot" and can
    compare monotonic timestamps. Random only if even that is unavailable.
    """
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    try:
        import psutil

        return f"nonlinux-{int(psutil.boot_time() // 10)}"
    except Exception:
        return "nonlinux-" + uuid.uuid4().hex[:12]


BOOT_ID = read_boot_id()


def clock_synchronized() -> bool | None:
    """True if systemd-timesyncd reports NTP sync; None if unknown (no RTC on the Pi!)."""
    marker = Path("/run/systemd/timesync/synchronized")
    if Path("/run/systemd").exists():
        return marker.exists()
    return None


class CachedClockSync:
    """clock_synchronized() checked at most every ``ttl_s`` (it touches the file system).

    Call it from writer threads, never from the control loop.
    """

    def __init__(self, ttl_s: float = 10.0, probe=clock_synchronized, clock: Clock = DEFAULT_CLOCK) -> None:  # type: ignore[no-untyped-def]
        self._ttl = ttl_s
        self._probe = probe
        self._clock = clock
        self._value: bool | None = None
        self._at: float | None = None

    def __call__(self) -> bool | None:
        now = self._clock()
        if self._at is None or now - self._at >= self._ttl:
            self._value = self._probe()
            self._at = now
        return self._value


@dataclass(frozen=True)
class Event:
    type: str
    mono: float
    wall: str
    data: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    run_id: str = ""

    def to_json(self, clock_synced: bool | None = None) -> str:
        head = {"type": self.type, "seq": self.seq, "run_id": self.run_id, "boot_id": BOOT_ID,
                "wall": self.wall, "mono": round(self.mono, 4), "clock_synced": clock_synced}
        return json.dumps({**head, **self.data}, ensure_ascii=False, default=str)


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
            self.events.append(Event(type, self._clock(), _now_wall(), data, len(self.events) + 1))

    def of_type(self, type: str) -> list[Event]:
        with self._lock:
            return [e for e in self.events if e.type == type]

    def types(self) -> list[str]:
        with self._lock:
            return [e.type for e in self.events]

    def close(self) -> None:
        pass


FILE_PREFIX = "events-"


class JsonlRecorder:
    """Appends events to ``<directory>/events-YYYYMMDD[-N].jsonl`` from a writer thread.

    Bounded disk use (O4): the current file is rotated beyond ``max_file_mb``;
    files older than ``retention_days`` and the oldest files beyond
    ``max_total_mb`` are deleted. Every event carries ``seq``, ``run_id`` and
    ``boot_id`` so the order is known even when the wall clock is wrong
    (the Pi has no RTC).
    """

    def __init__(
        self,
        directory: str | Path,
        *,
        max_queue: int = 1000,
        max_file_mb: float = 10.0,
        max_total_mb: float = 200.0,
        retention_days: int = 30,
        clock: Clock = DEFAULT_CLOCK,
        wall_clock: Clock = time.time,
    ) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._wall = wall_clock
        self._max_file = int(max_file_mb * 2**20)
        self._max_total = int(max_total_mb * 2**20)
        self._retention_s = retention_days * 86400
        self.run_id = uuid.uuid4().hex[:12]
        self._clock_synced = CachedClockSync()
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._queue: queue.Queue[Event | None] = queue.Queue(maxsize=max_queue)
        self._fh: Any = None
        self._path: Path | None = None
        self.dropped = 0
        self.write_errors = 0
        self.rotations = 0
        self.deleted_files = 0
        self._closed = False
        self._enforce_limits()
        self._thread = threading.Thread(target=self._run, name="event-writer", daemon=True)
        self._thread.start()

    def record(self, type: str, **data: Any) -> None:
        if self._closed:
            return
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        try:
            self._queue.put_nowait(Event(type, self._clock(), _now_wall(), data, seq, self.run_id))
        except queue.Full:
            self.dropped += 1

    # ---- writer thread ----------------------------------------------------

    def _day_path(self, index: int) -> Path:
        day = time.strftime("%Y%m%d", time.localtime(self._wall()))
        suffix = "" if index == 0 else f"-{index}"
        return self._dir / f"{FILE_PREFIX}{day}{suffix}.jsonl"

    def _target_path(self) -> Path:
        index = 0
        while True:
            path = self._day_path(index)
            if not path.exists() or path.stat().st_size < self._max_file:
                return path
            index += 1

    def _write(self, event: Event) -> None:
        line = event.to_json(self._clock_synced()) + "\n"
        target = self._target_path() if self._fh is None or self._needs_switch() else self._path
        if target != self._path:
            self._close_file()
            if self._path is not None:
                self.rotations += 1
                self._enforce_limits()
            self._path = target
            self._fh = target.open("a", encoding="utf-8")
        self._fh.write(line)
        self._fh.flush()

    def _needs_switch(self) -> bool:
        assert self._path is not None
        if self._path.name[len(FILE_PREFIX):len(FILE_PREFIX) + 8] != self._day_path(0).name[len(FILE_PREFIX):len(FILE_PREFIX) + 8]:
            return True  # new day
        try:
            return self._fh.tell() >= self._max_file
        except (OSError, ValueError):
            return True

    def _close_file(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                log.exception("event log close failed")
            self._fh = None

    def _enforce_limits(self) -> None:
        """Delete expired files, then the oldest ones beyond the total size limit."""
        try:
            files = sorted(self._dir.glob(f"{FILE_PREFIX}*.jsonl"), key=lambda p: p.stat().st_mtime)
            now = self._wall()
            keep = []
            for f in files:
                if f == self._path:
                    keep.append(f)
                elif now - f.stat().st_mtime > self._retention_s:
                    f.unlink()
                    self.deleted_files += 1
                else:
                    keep.append(f)
            total = sum(f.stat().st_size for f in keep)
            for f in keep:
                if total <= self._max_total:
                    break
                if f == self._path:
                    continue
                total -= f.stat().st_size
                f.unlink()
                self.deleted_files += 1
        except OSError:
            log.exception("event log retention failed")

    def _run(self) -> None:
        while True:
            event = self._queue.get()
            if event is None:
                self._close_file()
                return
            try:
                self._write(event)
            except OSError:
                self.write_errors += 1
                self._close_file()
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
