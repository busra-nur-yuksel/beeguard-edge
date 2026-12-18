"""Background vision worker.

Capture and inference run in their own thread, so a slow or hanging camera
or model can never block the control loop or the safety mechanisms. The
controller only calls :meth:`VisionWorker.latest`, which returns
immediately. A hung worker simply stops producing fresh results, which the
controller treats as "camera unreliable" (no deterrence).
"""

from __future__ import annotations

import logging
import threading
from typing import Protocol

from hardware.interfaces import DEFAULT_CLOCK, Clock, HealthStatus
from vision.camera import FrameSource
from vision.detector import Detector
from vision.quality import FrameQualityChecker
from vision.types import DetectorOutput, VisionResult

log = logging.getLogger(__name__)


class VisionFeed(Protocol):
    """What the controller needs from the vision pipeline (non-blocking)."""

    def start(self) -> None: ...

    def set_active(self, active: bool) -> None: ...

    def latest(self) -> VisionResult | None: ...

    def health(self) -> HealthStatus: ...

    def stop(self) -> None: ...


class VisionWorker:
    def __init__(
        self,
        source: FrameSource,
        detector: Detector,
        *,
        idle_wait_s: float = 0.05,
        error_backoff_s: float = 0.2,
        quality: FrameQualityChecker | None = None,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._source = source
        self._detector = detector
        self._quality = quality
        self._idle_wait_s = idle_wait_s
        self._error_backoff_s = error_backoff_s
        self._clock = clock
        self._lock = threading.Lock()
        self._latest: VisionResult | None = None
        self._active = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._source_open = False
        self._epoch = 0  # incremented on every activation
        self.frames_processed = 0
        self.frames_rejected = 0
        self.errors = 0

    # ---- controller-facing API (never blocks) -----------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="vision-worker", daemon=True)
        self._thread.start()

    def set_active(self, active: bool) -> None:
        with self._lock:
            if active and not self._active.is_set():
                self._epoch += 1
                self._latest = None
                self._active.set()
            elif not active:
                self._active.clear()
                self._latest = None  # never act on results from a previous episode

    def latest(self) -> VisionResult | None:
        with self._lock:
            return self._latest

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def health(self) -> HealthStatus:
        details: dict[str, object] = {
            "active": self._active.is_set(),
            "frames": self.frames_processed,
            "rejected": self.frames_rejected,
            "errors": self.errors,
        }
        if not self.is_alive:
            return HealthStatus(False, "worker thread not running", details)
        return HealthStatus(True, "ok", details)

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop.set()
        self._active.set()  # wake the loop so it can exit
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            if self._thread.is_alive():
                log.error("vision worker did not stop within %.1fs (hung capture/inference?)", timeout_s)
            self._thread = None
        self._close_source()

    # ---- worker thread ----------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._active.wait(self._idle_wait_s):
                continue
            if self._stop.is_set():
                break
            self.step()

    def step(self) -> VisionResult:
        """Capture + detect once and publish the result (also used directly in tests)."""
        started = self._clock()
        with self._lock:
            epoch = self._epoch
        try:
            if not self._source_open:
                self._source.open()
                self._source_open = True
            frame = self._source.read()
            report = None
            if self._quality is not None:
                report = self._quality.check(frame.data, self._clock() - frame.captured_at)
            if report is not None and not report.ok:
                self.frames_rejected += 1
                result = VisionResult(
                    frame_id=frame.frame_id,
                    captured_at=frame.captured_at,
                    completed_at=self._clock(),
                    ok=False,
                    rejected=report.reasons,
                    wall_time=frame.wall_time,
                    quality=report.metrics,
                )
            else:
                out = self._detector.detect(frame)
                if not isinstance(out, DetectorOutput):
                    out = DetectorOutput(tuple(out))
                result = VisionResult(
                    frame_id=frame.frame_id,
                    captured_at=frame.captured_at,
                    completed_at=self._clock(),
                    ok=True,
                    detections=out.detections,
                    human_checked=out.human_checked,
                    wall_time=frame.wall_time,
                    timings=out.timings,
                    quality={} if report is None else report.metrics,
                )
                self.frames_processed += 1
        except Exception as exc:  # camera / model failures must not kill the worker
            self.errors += 1
            log.warning("vision step failed: %s", exc)
            result = VisionResult(
                frame_id=-1,
                captured_at=started,
                completed_at=self._clock(),
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
            )
            self._stop.wait(self._error_backoff_s)
        with self._lock:
            if self._active.is_set() and epoch == self._epoch:
                self._latest = result
        return result

    def _close_source(self) -> None:
        if self._source_open:
            try:
                self._source.close()
            except Exception:
                log.exception("frame source close failed")
            self._source_open = False
