"""The bridge loop (Stage 5B): read -> map -> queue -> deliver, plus heartbeats.

Delivery rules:

* Per record the create goes first; while it is not delivered, its updates wait.
* A time that cannot be resolved yet (no NTP on this boot) defers the record
  without counting an attempt; a time that can never be resolved drops it.
* Network errors, 5xx, 408/429 and authentication failures: exponential
  backoff and the pass stops (the backend is unreachable or refusing).
* "Not paired" / "not found yet": backoff for that record only, give up after
  ``MAX_NOT_FOUND_ATTEMPTS``.
* Any other 4xx: the backend rejects the data; it is dropped and counted.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from bridge.client import ApiError, DeviceApiClient
from bridge.heartbeat import heartbeat_payload
from bridge.mapping import EventMapper, resolve_times
from bridge.queue import OutboxQueue
from bridge.source import EventLogReader, StatusView, read_status
from bridge.timebase import TimeBase, iso
from config import BeeGuardConfig

log = logging.getLogger("beeguard.bridge")

MAX_NOT_FOUND_ATTEMPTS = 12
PENDING_RECHECK_S = 15.0
NOT_FOUND_CODES = ("DEVICE_NOT_PAIRED", "THREAT_NOT_FOUND", "HUMAN_DETECTION_NOT_FOUND")


@dataclass
class BridgeStats:
    sent: int = 0
    failed: int = 0
    heartbeats_ok: int = 0
    heartbeats_failed: int = 0
    last_error: str | None = None
    backoff_until: float = 0.0
    passes: int = 0
    extra: dict[str, int] = field(default_factory=dict)


class Bridge:
    def __init__(
        self,
        cfg: BeeGuardConfig,
        client: DeviceApiClient,
        queue: OutboxQueue,
        reader: EventLogReader,
        timebase: TimeBase,
        status_path: Path,
        *,
        mono: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.queue = queue
        self.reader = reader
        self.timebase = timebase
        self.status_path = status_path
        self.mapper = EventMapper(cfg)
        self._mono = mono
        self._wall = wall
        self._next_heartbeat = 0.0
        self.stats = BridgeStats()
        self._stop = threading.Event()
        self.media = None  # bridge.media_uploader.MediaUploader (Stage 5E), set by bridge_main
        self.last_view: StatusView | None = None
        if reader.position is None:
            reader.position = queue.position()

    # ---- ingest ------------------------------------------------------------------------

    def ingest(self) -> int:
        events, position = self.reader.read()
        ops = [op for e in events for op in self.mapper.map(e)]
        if events or position != self.queue.position():
            self.queue.add(ops, position)
        return len(ops)

    # ---- heartbeat ---------------------------------------------------------------------

    def status_view(self) -> StatusView:
        return read_status(self.status_path, boot_id=self.timebase.boot_id, mono_now=self._mono(),
                           wall_now=self._wall(), stale_s=self.cfg.bridge.status_stale_s)

    def heartbeat(self, force: bool = False) -> bool | None:
        now = self._mono()
        if not force and now < self._next_heartbeat:
            return None
        self._next_heartbeat = now + self.cfg.bridge.heartbeat_interval_s
        view = self.status_view()
        self.last_view = view
        updated_at = None
        if view.fresh and view.status is not None:
            status, value = self.timebase.resolve_status(view.status)
            updated_at = value if status == "ok" else None
        try:
            self.client.heartbeat(heartbeat_payload(self.cfg, view, updated_at))
        except (ApiError, httpx.HTTPError, OSError) as exc:
            self.stats.heartbeats_failed += 1
            self.stats.last_error = f"heartbeat: {type(exc).__name__}"
            log.warning("heartbeat failed: %s", _describe(exc))
            return False
        self.stats.heartbeats_ok += 1
        return True

    # ---- delivery ----------------------------------------------------------------------

    def flush(self) -> tuple[int, int]:
        sent = failed = 0
        blocked: set[tuple[str, str]] = set()
        for item in self.queue.due():
            key = (item.kind, item.external_id)
            if key in blocked:
                continue
            payload, status = resolve_times(item.payload, self.timebase.resolve)
            if status == "pending":
                self.queue.defer(item.id, PENDING_RECHECK_S)
                blocked.add(key)
                continue
            if status == "unresolvable":
                self.queue.drop(item, "dropped_no_time")
                log.warning("dropped %s %s: no reliable time (unsynced clock, previous boot)", item.kind, item.op)
                blocked.add(key)
                continue
            try:
                self.client.send(item.kind, item.op, item.external_id, payload)
            except ApiError as exc:
                failed += 1
                self.stats.last_error = f"{exc.status} {exc.code}"
                if exc.code in NOT_FOUND_CODES:
                    if item.attempts + 1 >= MAX_NOT_FOUND_ATTEMPTS:
                        self.queue.drop(item, "dropped_not_found")
                    else:
                        self.queue.retry_later(item.id, item.attempts)
                    blocked.add(key)
                    continue
                if exc.retryable:
                    self.queue.retry_later(item.id, item.attempts)
                    break  # backend down / refusing: stop this pass
                self.queue.drop(item, "dropped_rejected")
                log.warning("backend rejected %s %s: %s", item.kind, item.op, _describe(exc))
                continue
            except (httpx.HTTPError, OSError) as exc:
                failed += 1
                self.stats.last_error = type(exc).__name__
                self.queue.retry_later(item.id, item.attempts)
                break
            self.queue.done(item.id)
            sent += 1
        self.stats.sent += sent
        self.stats.failed += failed
        return sent, failed

    # ---- loop --------------------------------------------------------------------------

    def step(self) -> None:
        self.stats.passes += 1
        self.ingest()
        self.heartbeat()
        self.flush()

    def run(self, max_duration_s: float | None = None) -> None:
        started = self._mono()
        log.info("bridge running: backend=%s queue=%d", self.cfg.bridge.backend_url, self.queue.size())
        if self.media is not None:
            self.media.start()  # separate lane/thread: uploads never delay heartbeats or events
        try:
            while not self._stop.is_set():
                try:
                    self.step()
                except Exception:
                    log.exception("bridge step failed")  # keep running; local protection is unaffected
                if max_duration_s is not None and self._mono() - started >= max_duration_s:
                    break
                self._stop.wait(self.cfg.bridge.poll_interval_s)
        finally:
            if self.media is not None:
                self.media.stop()
        log.info("bridge stopped: sent=%d failed=%d queue=%d", self.stats.sent, self.stats.failed,
                 self.queue.size())

    def request_stop(self) -> None:
        self._stop.set()


def _describe(exc: BaseException) -> str:
    """Error text without request details (headers could hold the device key)."""
    if isinstance(exc, ApiError):
        return f"{exc.status} {exc.code}"
    return type(exc).__name__


__all__ = ["Bridge", "BridgeStats", "iso"]
