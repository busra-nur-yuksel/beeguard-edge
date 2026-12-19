"""Durable, bounded SQLite outbox for backend operations (Stage 5B).

Adapted from the platform's edge agent queue, extended for this bridge:

* ``(kind, external_id, op)`` is unique: a create is stored once; later
  updates of the same record are MERGED (newer fields win, others are kept),
  so a throttled lastSeenAt update never erases an earlier deterrence flag.
* Order: per record, the create is always sent before its updates; records
  are sent oldest first. Original detection times live in the payload.
* Retries use exponential backoff (``base * 2**attempts`` capped).
* Bounded: beyond ``max_ops`` the oldest updates are dropped first, then the
  oldest creates; every drop is counted.
* The reader position (file + byte offset) is stored in the same database and
  committed in the same transaction as the operations it produced, so a crash
  can neither lose nor duplicate events (duplicates would be harmless anyway:
  the backend is idempotent on externalEventId).
* WAL journal + synchronous=FULL: committed data survives a power loss.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bridge.mapping import Op


@dataclass
class QueuedOp:
    id: int
    kind: str
    op: str
    external_id: str
    payload: dict[str, Any]
    attempts: int


def merge(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    out = dict(old)
    for k, v in new.items():
        if k == "deterrenceApplied":
            out[k] = bool(out.get(k)) or bool(v)  # never un-apply a deterrence
        elif k == "status" and out.get(k) == "resolved":
            continue  # resolved stays resolved
        else:
            out[k] = v
    return out


class OutboxQueue:
    def __init__(self, path: str | Path, max_ops: int = 5000, base_backoff_s: float = 5.0,
                 max_backoff_s: float = 600.0, clock: Callable[[], float] = time.time) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(p), check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        self.max_ops = max_ops
        self._base = base_backoff_s
        self._max_backoff = max_backoff_s
        self._clock = clock
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("""CREATE TABLE IF NOT EXISTS ops (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL, op TEXT NOT NULL, external_id TEXT NOT NULL,
                payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL, created_at REAL NOT NULL,
                UNIQUE(kind, external_id, op))""")
            self._db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            # Records whose create was dropped: their updates can never succeed.
            self._db.execute("""CREATE TABLE IF NOT EXISTS dropped (kind TEXT NOT NULL, external_id TEXT NOT NULL,
                PRIMARY KEY(kind, external_id))""")

    # ---- writing --------------------------------------------------------------------

    def add(self, ops: Iterable[Op], position: dict[str, Any] | None = None) -> None:
        """Enqueue operations and (optionally) the reader position, atomically."""
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for o in ops:
                    self._add_one(o, now)
                if position is not None:
                    self._set("reader_position", json.dumps(position))
                self._enforce_limit()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _add_one(self, o: Op, now: float) -> None:
        if self._db.execute("SELECT 1 FROM dropped WHERE kind=? AND external_id=?",
                            (o.kind, o.external_id)).fetchone():
            self._incr("dropped_orphan_updates", 1)
            return
        row = self._db.execute("SELECT id, payload FROM ops WHERE kind=? AND external_id=? AND op=?",
                               (o.kind, o.external_id, o.op)).fetchone()
        if row is None:
            self._db.execute(
                "INSERT INTO ops(kind, op, external_id, payload, next_attempt_at, created_at)"
                " VALUES (?,?,?,?,?,?)", (o.kind, o.op, o.external_id, json.dumps(o.payload), now, now))
        elif o.op == "update":
            merged = merge(json.loads(row[1]), o.payload)
            self._db.execute("UPDATE ops SET payload=? WHERE id=?", (json.dumps(merged), row[0]))
        # a second create for the same record is ignored (idempotent)

    def _enforce_limit(self) -> None:
        (count,) = self._db.execute("SELECT count(*) FROM ops").fetchone()
        overflow = count - self.max_ops
        if overflow <= 0:
            return
        victims = self._db.execute(
            "SELECT id, kind, external_id, op FROM ops ORDER BY (op='create'), id LIMIT ?", (overflow,)).fetchall()
        for op_id, kind, external_id, op in victims:
            if op == "create":
                self._drop_record(kind, external_id)
            else:
                self._db.execute("DELETE FROM ops WHERE id=?", (op_id,))
        self._incr("dropped_overflow", len(victims))

    def _drop_record(self, kind: str, external_id: str) -> None:
        self._db.execute("DELETE FROM ops WHERE kind=? AND external_id=?", (kind, external_id))
        self._db.execute("INSERT OR IGNORE INTO dropped(kind, external_id) VALUES (?,?)", (kind, external_id))

    # ---- reading / delivery ------------------------------------------------------------

    def due(self, limit: int = 50, *, media: bool = False) -> list[QueuedOp]:
        """Due operations, record by record (create first), oldest record first.

        Two lanes: event operations (``media=False``) and media uploads (``media=True``),
        so large uploads never hold back heartbeats, threats or human notifications.
        """
        lane = "o.kind = 'media'" if media else "o.kind != 'media'"
        with self._lock:
            rows = self._db.execute(
                "SELECT o.id, o.kind, o.op, o.external_id, o.payload, o.attempts FROM ops o"
                f" WHERE o.next_attempt_at <= ? AND {lane}"
                " ORDER BY (SELECT min(id) FROM ops p WHERE p.kind=o.kind AND p.external_id=o.external_id),"
                " (o.op != 'create'), o.id LIMIT ?", (self._clock(), limit)).fetchall()
        return [QueuedOp(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5]) for r in rows]

    def has_create(self, kind: str, external_id: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM ops WHERE kind=? AND external_id=? AND op='create'",
                                    (kind, external_id)).fetchone() is not None

    def is_dropped(self, kind: str, external_id: str) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM dropped WHERE kind=? AND external_id=?",
                                    (kind, external_id)).fetchone() is not None

    def events_due(self) -> int:
        """Event (non-media) operations that are due now: media waits for them."""
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM ops WHERE kind != 'media' AND next_attempt_at <= ?",
                                        (self._clock(),)).fetchone()[0])

    def done(self, op_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM ops WHERE id=?", (op_id,))

    def drop(self, item: QueuedOp, counter: str) -> None:
        """Give up on an operation; a dropped create takes its updates with it."""
        with self._lock:
            if item.op == "create":
                self._drop_record(item.kind, item.external_id)
            else:
                self._db.execute("DELETE FROM ops WHERE id=?", (item.id,))
            self._incr(counter, 1)

    def retry_later(self, op_id: int, attempts: int) -> float:
        delay = min(self._base * 2 ** attempts, self._max_backoff)
        with self._lock:
            self._db.execute("UPDATE ops SET attempts=?, next_attempt_at=? WHERE id=?",
                             (attempts + 1, self._clock() + delay, op_id))
        return delay

    def defer(self, op_id: int, seconds: float) -> None:
        """Not an error (e.g. waiting for NTP): no attempt is counted."""
        with self._lock:
            self._db.execute("UPDATE ops SET next_attempt_at=? WHERE id=?", (self._clock() + seconds, op_id))

    def size(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM ops").fetchone()[0])

    # ---- key/value (reader position, counters) ---------------------------------------

    def _set(self, key: str, value: str) -> None:
        self._db.execute("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, value))

    def _incr(self, key: str, n: int) -> None:
        row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        self._set(key, str(int(row[0]) + n if row else n))

    def get(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    def counter(self, key: str) -> int:
        value = self.get(key)
        return int(value) if value else 0

    def count(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._incr(key, n)

    def position(self) -> dict[str, Any] | None:
        value = self.get("reader_position")
        return None if value is None else dict(json.loads(value))

    def close(self) -> None:
        with self._lock:
            self._db.close()
