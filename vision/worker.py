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
from typing import Callable, Protocol

from hardware.interfaces import DEFAULT_CLOCK, Clock, HealthStatus
from vision.camera import FrameSource
from vision.detector import Detector
from vision.quality import FrameQualityChecker
from vision.types import DetectorOutput, Frame, VisionResult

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
        idle_probe_s: float = 0.0,
        stall_timeout_s: float = 10.0,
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
        self._idle_probe_s = idle_probe_s
        self._stall_timeout_s = stall_timeout_s
        self._step_started: float | None = None  # set while a capture/inference step runs
        self._last_frame_at: float | None = None  # last successful capture (step or probe)
        self._started_at: float | None = None
        self._probe_failures = 0
        self._source_error: str | None = None
        self.frames_processed = 0
        self.frames_rejected = 0
        self.errors = 0
        # Stage 5E: usable frames + detections are handed to the media recorder
        # (non-blocking; the camera keeps a single owner: this worker).
        self.on_frame: Callable[[Frame, VisionResult], None] | None = None
        self.tap_errors = 0

    # ---- controller-facing API (never blocks) -----------------------------

    def start(self) -> None:
        """Open the source now (camera faults surface at startup) and start the thread.

        Raises the source's error (e.g. CameraError) if it cannot be opened.
        """
        if self._thread is not None:
            return
        self._started_at = self._clock()
        if not self._source_open:
            try:
                self._source.open()
            except Exception as exc:
                self._source_error = f"{type(exc).__name__}: {exc}"
                raise
            self._source_open = True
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
        now = self._clock()
        step_started = self._step_started
        details: dict[str, object] = {
            "active": self._active.is_set(),
            "frames": self.frames_processed,
            "rejected": self.frames_rejected,
            "errors": self.errors,
            "probe_failures": self._probe_failures,
            "last_frame_age_s": None if self._last_frame_at is None else round(now - self._last_frame_at, 1),
        }
        if not self.is_alive:
            return HealthStatus(False, "worker thread not running", details)
        if step_started is not None and now - step_started > self._stall_timeout_s:
            return HealthStatus(False, f"capture/inference stalled for {now - step_started:.1f}s", details)
        if self._probe_failures >= 2:
            return HealthStatus(False, "camera probe failing", details)
        if self._idle_probe_s > 0 and self._started_at is not None:
            reference = self._last_frame_at if self._last_frame_at is not None else self._started_at
            if now - reference > 3 * self._idle_probe_s + self._stall_timeout_s:
                return HealthStatus(False, "no frame captured for too long", details)
        return HealthStatus(True, "ok", details)

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop.set()
        self._active.set()  # wake the loop so it can exit
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            if self._thread.is_alive():
                # Do NOT close the source under a thread that may still be inside
                # read()/detect(): closing native camera objects concurrently can crash.
                log.error("vision worker did not stop within %.1fs (hung capture/inference?); "
                          "source left open", timeout_s)
                self._thread = None
                return
            self._thread = None
        self._close_source()

    # ---- worker thread ----------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._active.wait(self._idle_wait_s):
                self._maybe_probe()
                continue
            if self._stop.is_set():
                break
            self.step()

    def _maybe_probe(self) -> None:
        """While idle, capture one frame now and then to prove the camera still works."""
        if self._idle_probe_s <= 0 or self._stop.is_set():
            return
        now = self._clock()
        reference = self._last_frame_at if self._last_frame_at is not None else self._started_at
        if reference is not None and now - reference < self._idle_probe_s:
            return
        self._step_started = now
        try:
            if not self._source_open:
                self._source.open()
                self._source_open = True
            self._source.read()
            self._last_frame_at = self._clock()
            self._probe_failures = 0
        except Exception as exc:
            self._probe_failures += 1
            self._last_frame_at = self._clock()  # retry after one probe interval
            log.warning("camera probe failed (%d): %s", self._probe_failures, exc)
        finally:
            self._step_started = None

    def step(self) -> VisionResult:
        """Capture + detect once and publish the result (also used directly in tests)."""
        started = self._clock()
        self._step_started = started
        with self._lock:
            epoch = self._epoch
        frame: Frame | None = None
        try:
            if not self._source_open:
                self._source.open()
                self._source_open = True
            frame = self._source.read()
            self._last_frame_at = self._clock()
            self._probe_failures = 0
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
        finally:
            self._step_started = None
        with self._lock:
            if self._active.is_set() and epoch == self._epoch:
                self._latest = result
        tap = self.on_frame
        if tap is not None and result.ok and frame is not None:
            try:
                tap(frame, result)
            except Exception:  # media must never disturb capture/inference
                self.tap_errors += 1
                log.exception("frame tap failed")
        return result

    def _close_source(self) -> None:
        if self._source_open:
            try:
                self._source.close()
            except Exception:
                log.exception("frame source close failed")
            self._source_open = False
