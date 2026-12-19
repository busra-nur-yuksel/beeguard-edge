"""Media upload lane of the cloud bridge (Stage 5E.3).

Runs in its own thread inside the bridge process so photo/video uploads never
delay heartbeats, threat events or human notifications (and the safety
controller never waits for anything: it is a different process).

Per media op (queue kind ``media``, the payload holds a FILE REFERENCE only):

1. Waits while event operations are due, and while the parent event's create is
   still queued: media is never attached to an event the backend does not know.
   If the parent was dropped, the media is dropped too.
2. Resolves the file strictly inside the media directory (``safe_media_path``)
   and verifies its SHA-256 against the recorded one (corrupt / missing files are
   reported to the backend as ``failed`` and dropped).
3. Announces the media (``pending`` in the app), uploads it with its checksum
   (the backend verifies it again) and deletes the local copy after success
   unless ``media.keep_uploaded``.
4. Network / 5xx / 429 / 401: exponential backoff (attempts counted); parent not
   found yet: limited retries; content rejected (4xx): dropped, reported failed.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import Callable

import httpx

from bridge.client import ApiError, DeviceApiClient
from bridge.mapping import resolve_times
from bridge.queue import OutboxQueue, QueuedOp
from bridge.timebase import TimeBase
from config import BeeGuardConfig
from media.store import MediaStore, safe_media_path

log = logging.getLogger("beeguard.bridge.media")

PARENT_KIND = {"animal": "threat", "human": "human"}
PARENT_WAIT_S = 10.0
NOT_FOUND = ("THREAT_NOT_FOUND", "HUMAN_DETECTION_NOT_FOUND", "DEVICE_NOT_PAIRED")


class MediaUploader:
    def __init__(
        self,
        cfg: BeeGuardConfig,
        client: DeviceApiClient,
        queue: OutboxQueue,
        timebase: TimeBase,
        media_dir: Path,
        *,
        store: MediaStore | None = None,
        sleep: Callable[[float], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.queue = queue
        self.timebase = timebase
        self.media_dir = media_dir
        self.store = store
        self.uploaded = 0
        self.failed = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sleep = sleep or self._stop.wait

    # ---- loop ---------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="bridge-media", daemon=True)
            self._thread.start()

    def stop(self, timeout_s: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                busy = self.step()
            except Exception:
                log.exception("media upload step failed")
                busy = False
            self._sleep(0.2 if busy else self.cfg.bridge.poll_interval_s)

    def step(self) -> bool:
        """At most one upload; True if something was attempted."""
        if self.queue.events_due():
            return False  # threats, humans and their updates go first
        for item in self.queue.due(10, media=True):
            if self._handle(item):
                return True
        return False

    # ---- one item ------------------------------------------------------------------------

    def _handle(self, item: QueuedOp) -> bool:
        p = item.payload
        parent_kind = PARENT_KIND.get(str(p.get("eventKind")))
        ref = str(p.get("eventRef") or "")
        if parent_kind is None or not ref:
            self.queue.drop(item, "media_invalid")
            return False
        if self.queue.is_dropped(parent_kind, ref):
            self.queue.drop(item, "media_dropped_parent")
            return False
        if self.queue.has_create(parent_kind, ref):
            self.queue.defer(item.id, PARENT_WAIT_S)  # the event itself is not delivered yet
            return False
        form, status = resolve_times({"capturedAt": p.get("capturedAt")}, self.timebase.resolve)
        if status == "pending":
            self.queue.defer(item.id, 15.0)
            return False
        captured_at = form["capturedAt"] if status == "ok" else None
        path = safe_media_path(self.media_dir, str(p.get("file") or ""))
        if path is None or not path.is_file():
            self._give_up(item, "media file missing on the device", "media_missing")
            return True
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != p.get("sha256") or len(data) != p.get("sizeBytes"):
            self._give_up(item, "media file corrupt on the device", "media_corrupt")
            return True
        try:
            self.client.announce_media({
                "mediaId": item.external_id, "eventKind": p["eventKind"], "eventRef": ref, "kind": p["kind"],
                "contentType": p["contentType"], "sizeBytes": p["sizeBytes"], "sha256": p["sha256"],
                "capturedAt": captured_at, "durationS": p.get("durationS"), "width": p.get("width"),
                "height": p.get("height"),
            })
            self.client.upload_media(p["eventKind"], ref, data, p["contentType"], {
                "mediaId": item.external_id, "sha256": p["sha256"], "capturedAt": captured_at,
                "width": p.get("width"), "height": p.get("height"),
            }, timeout=max(self.cfg.bridge.request_timeout_s, 60.0))
        except ApiError as exc:
            self.failed += 1
            if exc.code in NOT_FOUND:
                if item.attempts + 1 >= self.cfg.bridge.media_retry_limit:
                    self.queue.drop(item, "media_not_found")
                else:
                    self.queue.retry_later(item.id, item.attempts)
            elif exc.retryable:
                self.queue.retry_later(item.id, item.attempts)
            else:  # content rejected (415 / 413 / 422 / 409): retrying cannot help
                self._give_up(item, f"rejected by the backend ({exc.status} {exc.code})", "media_rejected",
                              notify=exc.status != 409)
            log.warning("media upload failed: %s %s", exc.status, exc.code)
            return True
        except (httpx.HTTPError, OSError) as exc:  # connection lost (also mid-upload): retry later
            self.failed += 1
            self.queue.retry_later(item.id, item.attempts)
            log.warning("media upload interrupted: %s", type(exc).__name__)
            return True
        self.queue.done(item.id)
        self.uploaded += 1
        if not self.cfg.media.keep_uploaded:
            self._delete_local(item.external_id, path)
        return True

    def _give_up(self, item: QueuedOp, reason: str, counter: str, notify: bool = True) -> None:
        self.queue.drop(item, counter)
        self.failed += 1
        if notify:
            try:
                self.client.media_failed(item.external_id, reason)  # shown as "failed" in the app
            except (ApiError, httpx.HTTPError, OSError):
                pass  # the media may never have been announced; nothing else to do

    def _delete_local(self, media_id: str, path: Path) -> None:
        if self.store is not None:
            self.store.remove(media_id)
            return
        for p in (path, path.with_suffix(".json")):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
