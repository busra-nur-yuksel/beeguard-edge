"""Reading the controller's local outputs (Stage 5B): event log and status file.

Event log: ``events-YYYYMMDD[-N].jsonl`` files written by core.events.JsonlRecorder
(rotated by day and size, old files deleted by retention). The reader keeps a
position ``{"file": name, "offset": bytes}`` and only consumes COMPLETE lines,
so a line being written (or cut off by a crash) is never half-parsed.

* Rotation: when the current file is exhausted and a newer file exists, the
  reader continues with the next file in (date, index) order.
* Retention: if the stored file was deleted, reading continues with the next
  newer file and the loss is counted (``files_lost``).
* Invalid lines are skipped and counted (``bad_lines``).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FILE_RE = re.compile(r"^events-(\d{8})(?:-(\d+))?\.jsonl$")
MAX_BATCH_BYTES = 1 << 20


def _order(name: str) -> tuple[str, int] | None:
    m = FILE_RE.match(name)
    if m is None:
        return None
    return m.group(1), int(m.group(2) or 0)


@dataclass
class EventLogReader:
    directory: Path
    position: dict[str, Any] | None = None
    bad_lines: int = 0
    files_lost: int = 0
    _pending: list[dict[str, Any]] = field(default_factory=list)

    def files(self) -> list[str]:
        try:
            names = [n for n in os.listdir(self.directory) if _order(n) is not None]
        except OSError:
            return []
        return sorted(names, key=lambda n: _order(n))  # type: ignore[arg-type,return-value]

    def read(self) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """New complete events and the position after them (commit both together)."""
        events: list[dict[str, Any]] = []
        files = self.files()
        if not files:
            return events, self.position
        pos = self.position
        if pos is None or _order(pos["file"]) is None:
            pos = {"file": files[0], "offset": 0}
        elif pos["file"] not in files:
            newer = [f for f in files if _order(f) > _order(pos["file"])]  # type: ignore[operator]
            self.files_lost += 1
            if not newer:
                return events, self.position
            pos = {"file": newer[0], "offset": 0}
        budget = MAX_BATCH_BYTES
        while budget > 0:
            path = self.directory / pos["file"]
            try:
                with path.open("rb") as fh:
                    fh.seek(pos["offset"])
                    chunk = fh.read(budget)
            except OSError:
                chunk = b""
            end = chunk.rfind(b"\n")
            if end >= 0:
                for raw in chunk[:end].split(b"\n"):
                    if not raw.strip():
                        continue
                    try:
                        doc = json.loads(raw)
                    except ValueError:
                        self.bad_lines += 1
                        continue
                    if isinstance(doc, dict):
                        events.append(doc)
                    else:
                        self.bad_lines += 1
                pos = {"file": pos["file"], "offset": pos["offset"] + end + 1}
                budget -= end + 1
                continue
            # no complete line left in this file: move on only if a newer file exists
            newer = [f for f in files if _order(f) > _order(pos["file"])]  # type: ignore[operator]
            if not newer:
                break
            if chunk:  # an unterminated tail in an OLD file can never complete
                self.bad_lines += 1
            pos = {"file": newer[0], "offset": 0}
        self.position = pos
        return events, pos


@dataclass(frozen=True)
class StatusView:
    """The controller's status file as the bridge sees it."""

    status: dict[str, Any] | None
    fresh: bool
    reason: str  # "ok" | "missing" | "unreadable" | "stale" | "other boot"
    age_s: float | None


def read_status(path: Path, *, boot_id: str, mono_now: float, wall_now: float,
                stale_s: float) -> StatusView:
    """Fresh only if written recently ON THIS BOOT (monotonic), else stale/missing."""
    try:
        raw = path.read_text(encoding="utf-8")
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return StatusView(None, False, "missing", None)
    except OSError:
        return StatusView(None, False, "unreadable", None)
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except ValueError:
        return StatusView(None, False, "unreadable", None)
    if doc.get("boot_id") == boot_id and isinstance(doc.get("mono"), (int, float)):
        age = mono_now - float(doc["mono"])
    elif doc.get("boot_id") != boot_id:
        return StatusView(doc, False, "other boot", None)
    else:
        age = wall_now - mtime
    if age > stale_s:
        return StatusView(doc, False, "stale", age)
    return StatusView(doc, True, "ok", age)
