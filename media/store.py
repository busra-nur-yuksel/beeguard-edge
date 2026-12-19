"""Local media storage on the device (Stage 5E).

* Files: ``<media_id>.jpg|.mp4`` plus a JSON sidecar ``<media_id>.json`` with the
  metadata. Media ids are ``m-<32 hex>`` (random): nothing personal, no device key.
* Writes are atomic: data goes to ``<media_id>.<ext>.part``, is validated and only
  then renamed. Leftover ``.part`` files (crash, power loss) are deleted at start.
* Bounded: new media is REFUSED (never overwriting older evidence) when the
  directory exceeds ``max_storage_mb`` or the disk has less than
  ``min_free_disk_mb`` free. Files not uploaded within the retention period
  (animal / human) are deleted with their sidecar.
* :func:`safe_media_path` is the only way to turn a name from the event log into
  a path: it accepts exactly ``m-<hex>.<jpg|mp4>`` inside the media directory.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable

MEDIA_ID_RE = re.compile(r"^m-[0-9a-f]{32}$")
FILE_RE = re.compile(r"^(m-[0-9a-f]{32})\.(jpg|mp4)$")
CONTENT_TYPES = {"jpg": "image/jpeg", "mp4": "video/mp4"}


def new_media_id() -> str:
    return "m-" + uuid.uuid4().hex


def safe_media_path(directory: Path, name: str) -> Path | None:
    if not isinstance(name, str) or FILE_RE.match(name) is None:
        return None
    root = directory.resolve()
    path = (root / name).resolve()
    return path if path.parent == root else None


class MediaStore:
    def __init__(
        self,
        directory: str | Path,
        *,
        max_bytes: int,
        min_free_bytes: int,
        retention_s: dict[str, float],
        wall: Callable[[], float] = time.time,
        disk_free: Callable[[Path], int] | None = None,
    ) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.min_free_bytes = min_free_bytes
        self.retention_s = retention_s
        self._wall = wall
        self._disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)

    # ---- capacity -------------------------------------------------------------------

    def usage_bytes(self) -> int:
        total = 0
        for p in self.dir.iterdir():
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    def can_store(self, expected_bytes: int) -> tuple[bool, str]:
        try:
            if self._disk_free(self.dir) - expected_bytes < self.min_free_bytes:
                return False, "disk almost full"
        except OSError:
            return False, "disk state unknown"
        if self.usage_bytes() + expected_bytes > self.max_bytes:
            return False, "media storage limit reached"
        return True, ""

    # ---- writing ----------------------------------------------------------------------

    def part_path(self, media_id: str, ext: str) -> Path:
        assert MEDIA_ID_RE.match(media_id) and ext in CONTENT_TYPES
        return self.dir / f"{media_id}.{ext}.part"

    def commit(self, part: Path, media_id: str, ext: str, meta: dict[str, Any]) -> Path:
        """Rename a validated .part file and write its sidecar (both atomic)."""
        final = self.dir / f"{media_id}.{ext}"
        os.replace(part, final)
        self.write_meta(media_id, {**meta, "media_id": media_id, "file": final.name,
                                   "stored_wall": self._wall(), "announced": False})
        return final

    def write_meta(self, media_id: str, meta: dict[str, Any]) -> None:
        tmp = self.dir / f"{media_id}.json.part"
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.dir / f"{media_id}.json")

    def read_meta(self, media_id: str) -> dict[str, Any] | None:
        try:
            return dict(json.loads((self.dir / f"{media_id}.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    def mark_announced(self, media_id: str) -> None:
        meta = self.read_meta(media_id)
        if meta is not None:
            self.write_meta(media_id, {**meta, "announced": True})

    # ---- housekeeping ----------------------------------------------------------------

    def cleanup_partials(self) -> int:
        removed = 0
        for p in self.dir.glob("*.part"):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def sidecars(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self.dir.glob("m-*.json")):
            meta = self.read_meta(p.stem)
            if meta is not None:
                out.append(meta)
        return out

    def unannounced(self) -> list[dict[str, Any]]:
        """Media finalized but never reported in the event log (crash in between)."""
        return [m for m in self.sidecars() if not m.get("announced")
                and safe_media_path(self.dir, str(m.get("file"))) is not None
                and (self.dir / str(m.get("file"))).exists()]

    def remove(self, media_id: str) -> None:
        if not MEDIA_ID_RE.match(media_id):
            return
        for ext in ("jpg", "mp4", "json"):
            try:
                (self.dir / f"{media_id}.{ext}").unlink()
            except FileNotFoundError:
                pass

    def prune_expired(self) -> list[str]:
        """Delete files older than their retention (animal / human). Returns media ids."""
        now = self._wall()
        removed = []
        for meta in self.sidecars():
            limit = self.retention_s.get(str(meta.get("event_kind")), min(self.retention_s.values()))
            if now - float(meta.get("stored_wall", now)) > limit:
                self.remove(str(meta["media_id"]))
                removed.append(str(meta["media_id"]))
        # orphan media files without sidecar (should not exist): apply the shortest retention
        for p in self.dir.iterdir():
            m = FILE_RE.match(p.name)
            if m and not (self.dir / f"{m.group(1)}.json").exists():
                try:
                    if now - p.stat().st_mtime > min(self.retention_s.values()):
                        p.unlink()
                        removed.append(m.group(1))
                except OSError:
                    pass
        return removed
