"""Minimal MP4 (ISO BMFF) checks: structure and duration, without third-party code.

Used to accept a finished clip (``ftyp`` first, ``moov`` with ``mvhd`` present,
``mdat`` present) and to read its duration.
"""

from __future__ import annotations

import struct
from pathlib import Path


def _boxes(data: bytes, start: int, end: int):  # type: ignore[no-untyped-def]
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind.decode("latin-1"), pos + header, pos + size
        pos += size


def mp4_duration_s(data: bytes) -> float | None:
    """Duration from moov/mvhd, or None if the file is not a complete MP4."""
    top = {kind: (a, b) for kind, a, b in _boxes(data, 0, len(data))}
    if not data[4:8] == b"ftyp" or "moov" not in top or "mdat" not in top:
        return None
    a, b = top["moov"]
    for kind, ia, ib in _boxes(data, a, b):
        if kind != "mvhd" or ib - ia < 20:
            continue
        version = data[ia]
        if version == 1 and ib - ia >= 32:
            timescale, duration = struct.unpack(">IQ", data[ia + 20:ia + 32])
        else:
            timescale, duration = struct.unpack(">II", data[ia + 12:ia + 20])
        return None if timescale == 0 else duration / timescale
    return None


def valid_mp4(path: Path) -> float | None:
    try:
        return mp4_duration_s(path.read_bytes())
    except OSError:
        return None


def valid_jpeg(data: bytes) -> bool:
    return data[:3] == b"\xff\xd8\xff" and data[-2:] == b"\xff\xd9"
