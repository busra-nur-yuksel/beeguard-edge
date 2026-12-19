"""Periodic status snapshot for the cloud bridge (Stage 5A).

The controller hands the latest ``beeguard.status/3`` dict to :meth:`submit`
(non-blocking: a single slot, the newest value wins). A writer thread adds the
clock-sync flag and writes the file atomically (temp file + ``os.replace``),
so the bridge never reads a half-written file.

The bridge treats the file as stale - and reports the device as NOT healthy -
when it is too old (``mono`` against its own monotonic clock on the same boot,
otherwise the file's modification time).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from core.events import CachedClockSync

log = logging.getLogger(__name__)


class StatusFileWriter:
    def __init__(self, path: str | Path, clock_sync: CachedClockSync | None = None) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._clock_sync = clock_sync if clock_sync is not None else CachedClockSync()
        self._lock = threading.Lock()
        self._pending: dict[str, Any] | None = None
        self._wake = threading.Event()
        self._closed = False
        self.writes = 0
        self.errors = 0
        self.replaced = 0  # snapshots superseded before they were written
        self._thread = threading.Thread(target=self._run, name="status-writer", daemon=True)
        self._thread.start()

    @property
    def path(self) -> Path:
        return self._path

    def submit(self, status: dict[str, Any]) -> None:
        """Never blocks on I/O; safe to call from the control loop."""
        with self._lock:
            if self._pending is not None:
                self.replaced += 1
            self._pending = status
        self._wake.set()

    def _take(self) -> dict[str, Any] | None:
        with self._lock:
            item, self._pending = self._pending, None
            return item

    def _write(self, status: dict[str, Any]) -> None:
        doc = {**status, "clock_synced": self._clock_sync()}
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(doc, ensure_ascii=False, default=str), encoding="utf-8")
            os.replace(tmp, self._path)
            self.writes += 1
        except OSError:
            self.errors += 1
            log.exception("status file write failed")

    def _run(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            item = self._take()
            if item is not None:
                self._write(item)
            if self._closed and self._pending is None:
                return

    def close(self, final: dict[str, Any] | None = None, timeout_s: float = 2.0) -> None:
        """Write a last snapshot (e.g. state SHUTDOWN) and stop the thread."""
        if self._closed:
            return
        if final is not None:
            self.submit(final)
        self._closed = True
        self._wake.set()
        self._thread.join(timeout=timeout_s)
