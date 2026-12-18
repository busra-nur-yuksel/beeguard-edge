"""Tiny persistent state (welfare limits must survive restarts).

Stored: wall-clock times of recent deterrence activations and the end of the
last cooldown. Writes are atomic (temporary file + ``os.replace``). A missing
file means "no history"; a corrupt file is reported and treated
conservatively by the caller.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)


class StateStore(Protocol):
    corrupt: bool

    def load(self) -> dict[str, Any]: ...

    def save(self, state: dict[str, Any]) -> None: ...


class MemoryStateStore:
    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self.state: dict[str, Any] = dict(initial or {})
        self.corrupt = False
        self.saves = 0

    def load(self) -> dict[str, Any]:
        return dict(self.state)

    def save(self, state: dict[str, Any]) -> None:
        self.state = dict(state)
        self.saves += 1


class FileStateStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self.corrupt = False

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.error("state file %s unreadable: %s", self._path, exc)
            self.corrupt = True
            return {}
        if not isinstance(data, dict):
            self.corrupt = True
            return {}
        return data

    def save(self, state: dict[str, Any]) -> None:
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(self._path.suffix + ".tmp")
                tmp.write_text(json.dumps(state), encoding="utf-8")
                os.replace(tmp, self._path)
            except OSError:
                log.exception("state file %s could not be written", self._path)
