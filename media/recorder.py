"""Media thread: event photos and clips from the vision worker's frames (Stage 5E).

Producer side (any thread, NEVER blocks, never raises):

* :meth:`MediaRecorder.offer` - the vision worker hands over every usable frame
  with its detections (bounded queue; frames are dropped and counted when full).
* :meth:`trigger` / :meth:`extend` / :meth:`end` - the controller marks a confirmed
  animal episode or a human event; PIR motion alone never triggers media.

Media thread:

* Frames are downscaled to the video size, JPEG-compressed and kept in a
  :class:`~media.ring.FrameRing` (pre-event buffer, bounded by frames AND bytes).
* Photo: the sharpest qualifying frame in ``photo_window_s`` (animal: shows the
  event's species; human: shows a human), JPEG at ``photo_jpeg_quality`` lowered
  until it fits ``photo_max_kb``. Too blurry -> no photo (reported).
* Video: pre-buffer + live frames resampled to a constant ``video_fps`` and piped to
  ffmpeg until ``post_s`` after the last activity, never longer than ``max_s``.
* One photo and one clip per event; ``min_interval_s`` and ``max_events_per_hour``
  per kind; storage limits from :class:`~media.store.MediaStore`.
* Privacy: if ``capture_human`` is false, no human media is made AND any animal
  photo/clip that shows a human is withheld (deleted, reported as withheld).
* Results are reported as events (``media_saved`` / ``media_skipped`` /
  ``media_withheld`` / ``media_error``); the bridge uploads ``media_saved`` files.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from config import BeeGuardConfig
from core.events import EventRecorder
from hardware.interfaces import HealthStatus
from media.encoder import FfmpegClipWriter, find_ffmpeg
from media.mp4 import valid_jpeg, valid_mp4
from media.ring import BufferedFrame, FrameRing
from media.store import CONTENT_TYPES, MediaStore, new_media_id
from vision.types import Frame, VisionResult

log = logging.getLogger(__name__)

KINDS = ("animal", "human")
HOUR_S = 3600.0


@dataclass
class _PhotoTask:
    kind: str
    event_id: str
    label: str | None
    deadline: float
    best: tuple[float, Frame, BufferedFrame] | None = None  # (sharpness, original, buffered)


@dataclass
class _ClipSession:
    kind: str
    event_id: str
    media_id: str
    writer: Any
    part: Any
    start_t: float
    hard_end: float
    last_activity: float
    next_out: float | None = None
    frames_in: int = 0
    frames_out: int = 0
    has_human: bool = False
    first_wall: float = 0.0
    first_mono: float = 0.0
    failed: bool = False


@dataclass
class MediaStats:
    frames_offered: int = 0
    frames_dropped: int = 0
    frames_buffered: int = 0
    photos: int = 0
    videos: int = 0
    skipped: int = 0
    withheld: int = 0
    errors: int = 0
    extra: dict[str, int] = field(default_factory=dict)


class MediaRecorder:
    def __init__(
        self,
        cfg: BeeGuardConfig,
        store: MediaStore,
        recorder: EventRecorder,
        *,
        clock: Callable[[], float] = time.monotonic,
        writer_factory: Callable[..., Any] | None = None,
        ffmpeg: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.m = cfg.media
        self.store = store
        self._rec = recorder
        self._clock = clock
        self._human_labels = set(cfg.vision.human_labels)
        self._human_min = cfg.vision.human_min_confidence
        self._ffmpeg = ffmpeg if ffmpeg is not None else (find_ffmpeg(self.m) if self.m.video_enabled else None)
        self._writer_factory = writer_factory or (
            (lambda part: FfmpegClipWriter(self._ffmpeg, self.m, part)) if self._ffmpeg else None)
        max_frames = int(self.m.pre_s * self.m.video_fps) + self.m.video_fps  # 1 s margin
        self.ring = FrameRing(max(1, max_frames), int(self.m.buffer_max_mb * 2**20))
        self._frames: queue.Queue[tuple[Frame, VisionResult]] = queue.Queue(maxsize=self.m.frame_queue)
        self._cmds: queue.Queue[tuple[str, tuple]] = queue.Queue(maxsize=256)  # type: ignore[type-arg]
        self._recent: deque[tuple[Frame, BufferedFrame]] = deque(maxlen=3)  # originals for photos
        self._photos: dict[str, _PhotoTask] = {}
        self._clips: dict[str, _ClipSession] = {}
        self._known: set[str] = set()  # events that already got media (one set per event)
        self._last_start: dict[str, float] = {}
        self._hourly: dict[str, deque[float]] = {k: deque() for k in KINDS}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_prune = 0.0
        self.stats = MediaStats()

    # ---- producer API (non-blocking) ----------------------------------------------

    def offer(self, frame: Frame, result: VisionResult) -> None:
        if frame.data is None or not result.ok:
            return
        self.stats.frames_offered += 1
        try:
            self._frames.put_nowait((frame, result))
        except queue.Full:
            self.stats.frames_dropped += 1

    def trigger(self, kind: str, event_id: str, label: str | None, mono: float) -> None:
        self._cmd("trigger", kind, event_id, label, mono)

    def extend(self, event_id: str, mono: float) -> None:
        self._cmd("extend", event_id, mono)

    def end(self, event_id: str, mono: float) -> None:
        self._cmd("extend", event_id, mono)  # post-roll counts from the end of the event

    def _cmd(self, name: str, *args: Any) -> None:
        try:
            self._cmds.put_nowait((name, args))
        except queue.Full:
            self.stats.extra["commands_dropped"] = self.stats.extra.get("commands_dropped", 0) + 1

    # ---- lifecycle ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        try:
            removed = self.store.cleanup_partials()
            if removed:
                self._record("media_error", reason=f"{removed} unfinished media file(s) from a previous run deleted")
            for meta in self.store.unannounced():  # crash between finalize and event
                self._announce(meta)
            self.store.prune_expired()
        except OSError:
            log.exception("media store housekeeping failed")
        self._thread = threading.Thread(target=self._run, name="media", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 30.0) -> None:
        """Finish open clips (shutdown), then stop the thread."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
            if self._thread.is_alive():
                log.error("media thread did not stop in %.0fs", timeout_s)
            self._thread = None

    @property
    def video_available(self) -> bool:
        return self._writer_factory is not None and self.m.video_enabled

    def health(self) -> HealthStatus:
        details = {"frames": self.stats.frames_offered, "dropped": self.stats.frames_dropped,
                   "buffer_frames": len(self.ring), "buffer_bytes": self.ring.bytes,
                   "photos": self.stats.photos, "videos": self.stats.videos, "errors": self.stats.errors,
                   "video_encoder": bool(self.video_available)}
        if self._thread is None or not self._thread.is_alive():
            return HealthStatus(False, "media thread not running", details)
        if self.m.video_enabled and not self.video_available:
            return HealthStatus(False, "video encoder (ffmpeg) not available", details)
        return HealthStatus(True, "ok", details)

    # ---- media thread ---------------------------------------------------------------

    def _run(self) -> None:
        while True:
            try:
                self._drain_commands()
                try:
                    frame, result = self._frames.get(timeout=0.05)
                    self._on_frame(frame, result)
                except queue.Empty:
                    pass
                self._tick(self._clock())
            except Exception:  # never let the media thread die silently
                self.stats.errors += 1
                log.exception("media thread error")
            if self._stop.is_set():
                self._drain_commands()
                self._finish_all()
                return

    def _drain_commands(self) -> None:
        while True:
            try:
                name, args = self._cmds.get_nowait()
            except queue.Empty:
                return
            if name == "trigger":
                self._on_trigger(*args)
            elif name == "extend":
                event_id, mono = args
                clip = self._clips.get(event_id)
                if clip is not None:
                    clip.last_activity = max(clip.last_activity, mono)

    def _allowed(self, kind: str, now: float) -> str | None:
        m = self.m
        if kind == "human" and not m.capture_human:
            return "human image collection disabled (media.capture_human)"
        if kind == "animal" and not m.capture_animal:
            return "animal media disabled (media.capture_animal)"
        last = self._last_start.get(kind)
        if last is not None and now - last < m.min_interval_s:
            return "rate limited (media.min_interval_s)"
        hourly = self._hourly[kind]
        while hourly and now - hourly[0] > HOUR_S:
            hourly.popleft()
        if len(hourly) >= m.max_events_per_hour:
            return "hourly media limit reached"
        return None

    def _on_trigger(self, kind: str, event_id: str, label: str | None, mono: float) -> None:
        if kind not in KINDS or event_id in self._known:
            return  # one photo + one clip per event: re-detections only extend the clip
        self._known.add(event_id)
        now = self._clock()
        reason = self._allowed(kind, now)
        if reason is not None:
            self._skip(kind, event_id, "event", reason)
            return
        self._last_start[kind] = now
        self._hourly[kind].append(now)
        if self.m.photo_enabled:
            task = _PhotoTask(kind, event_id, label, deadline=now + self.m.photo_window_s)
            for original, buffered in self._recent:  # frames just before the trigger
                if mono - buffered.captured_at <= 1.0:
                    self._photo_candidate(task, original, buffered)
            self._photos[event_id] = task
        if self.m.video_enabled:
            self._start_clip(kind, event_id, mono, now)

    # ---- frames ---------------------------------------------------------------------

    def _on_frame(self, frame: Frame, result: VisionResult) -> None:
        import cv2

        img = frame.data
        small = cv2.resize(img, (self.m.video_width, self.m.video_height), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(cv2.resize(small, (320, 240)), cv2.COLOR_BGR2GRAY)
        sharp = float(cv2.Laplacian(gray, cv2.CV_32F).var())
        ok, enc = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, self.m.buffer_jpeg_quality])
        if not ok:
            self.stats.errors += 1
            return
        labels = frozenset(d.label for d in result.detections)
        has_human = any(d.label in self._human_labels and d.confidence >= self._human_min
                        for d in result.detections)
        bf = BufferedFrame(frame.frame_id, frame.captured_at, frame.wall_time, enc.tobytes(),
                           self.m.video_width, self.m.video_height, sharp, labels, has_human)
        self.ring.push(bf)
        self.stats.frames_buffered += 1
        self._recent.append((frame, bf))
        for task in self._photos.values():
            self._photo_candidate(task, frame, bf)
        for clip in self._clips.values():
            self._feed(clip, bf)

    def _photo_candidate(self, task: _PhotoTask, original: Frame, bf: BufferedFrame) -> None:
        if task.kind == "human":
            ok = bf.has_human
        else:
            ok = (task.label in bf.labels if task.label else bool(bf.labels - self._human_labels))
            if bf.has_human and not self.m.capture_human:
                ok = False  # never pick an animal photo that shows a person
        if not ok or bf.sharpness < self.m.photo_min_sharpness:
            return
        if task.best is None or bf.sharpness > task.best[0]:
            task.best = (bf.sharpness, original, bf)

    # ---- clips -----------------------------------------------------------------------

    def _start_clip(self, kind: str, event_id: str, mono: float, now: float) -> None:
        if self._writer_factory is None:
            self._skip(kind, event_id, "video", "video encoder (ffmpeg) not available")
            return
        ok, reason = self.store.can_store(int(self.m.video_max_mb * 2**20))
        if not ok:
            self._skip(kind, event_id, "video", reason)
            return
        media_id = new_media_id()
        part = self.store.part_path(media_id, "mp4")
        try:
            writer = self._writer_factory(part)
        except OSError as exc:
            self._error(kind, event_id, "video", f"encoder start failed: {type(exc).__name__}")
            return
        start_t = mono - self.m.pre_s
        clip = _ClipSession(kind, event_id, media_id, writer, part, start_t=start_t,
                            hard_end=start_t + self.m.max_s, last_activity=mono)
        self._clips[event_id] = clip
        for bf in self.ring.since(start_t):  # pre-event frames
            self._feed(clip, bf)

    def _feed(self, clip: _ClipSession, bf: BufferedFrame) -> None:
        if clip.failed or bf.captured_at < clip.start_t or bf.captured_at > clip.hard_end:
            return
        dt = 1.0 / self.m.video_fps
        if clip.next_out is None:
            clip.next_out = bf.captured_at
            clip.first_mono, clip.first_wall = bf.captured_at, bf.wall_time
        clip.frames_in += 1
        clip.has_human = clip.has_human or bf.has_human
        repeats = 0
        while clip.next_out <= bf.captured_at + 1e-9:
            if repeats >= 2 * self.m.video_fps:  # long camera gap: do not fill seconds of copies
                clip.next_out = bf.captured_at + dt
                break
            if not clip.writer.write(bf.jpeg):
                clip.failed = True
                return
            clip.frames_out += 1
            repeats += 1
            clip.next_out += dt

    def _tick(self, now: float) -> None:
        for event_id, task in list(self._photos.items()):
            if now >= task.deadline:
                del self._photos[event_id]
                self._finish_photo(task)
        for event_id, clip in list(self._clips.items()):
            if clip.failed or now >= clip.hard_end or now >= clip.last_activity + self.m.post_s:
                del self._clips[event_id]
                self._finish_clip(clip)
        if now >= self._next_prune:
            self._next_prune = now + HOUR_S
            try:
                for media_id in self.store.prune_expired():
                    self._record("media_expired", media_id=media_id)
            except OSError:
                log.exception("media retention failed")

    def _finish_all(self) -> None:
        for task in list(self._photos.values()):
            self._finish_photo(task)
        self._photos.clear()
        for clip in list(self._clips.values()):
            self._finish_clip(clip)
        self._clips.clear()

    # ---- finalizing ------------------------------------------------------------------

    def _finish_photo(self, task: _PhotoTask) -> None:
        import cv2

        if task.best is None:
            self._skip(task.kind, task.event_id, "photo", "no sharp qualifying frame")
            return
        _, original, bf = task.best
        img = original.data
        h, w = img.shape[:2]
        if self.m.photo_max_width and w > self.m.photo_max_width:
            scale = self.m.photo_max_width / w
            img = cv2.resize(img, (self.m.photo_max_width, max(2, int(h * scale))), interpolation=cv2.INTER_AREA)
            h, w = img.shape[:2]
        quality = self.m.photo_jpeg_quality
        data = b""
        while quality >= 30:
            ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
            data = enc.tobytes() if ok else b""
            if data and len(data) <= self.m.photo_max_kb * 1024:
                break
            quality -= 10
        if not data or len(data) > self.m.photo_max_kb * 1024 or not valid_jpeg(data):
            self._error(task.kind, task.event_id, "photo", "photo could not be encoded within photo_max_kb")
            return
        ok, reason = self.store.can_store(len(data))
        if not ok:
            self._skip(task.kind, task.event_id, "photo", reason)
            return
        media_id = new_media_id()
        part = self.store.part_path(media_id, "jpg")
        try:
            part.write_bytes(data)
            meta = self._meta(task.kind, task.event_id, "photo", data, w, h, None,
                              bf.captured_at, bf.wall_time, extra={"sharpness": round(bf.sharpness, 1),
                                                                    "jpeg_quality": quality})
            self.store.commit(part, media_id, "jpg", meta)
        except OSError as exc:
            self._error(task.kind, task.event_id, "photo", f"write failed: {type(exc).__name__}")
            return
        self.stats.photos += 1
        self._announce(self.store.read_meta(media_id) or meta)

    def _finish_clip(self, clip: _ClipSession) -> None:
        ok, err = clip.writer.close()
        part = clip.part
        try:
            if clip.frames_out == 0 and not clip.failed:
                self._skip(clip.kind, clip.event_id, "video", "no frames (camera fault or invalid images)")
                return
            if clip.failed or not ok:
                self._error(clip.kind, clip.event_id, "video", err or "encoder pipe closed")
                return
            duration = valid_mp4(part)
            size = part.stat().st_size if part.exists() else 0
            if duration is None or size == 0:
                self._error(clip.kind, clip.event_id, "video", "encoded file is not a complete MP4")
                return
            if size > self.m.video_max_mb * 2**20 or duration > self.m.max_s + 1.0:
                self._error(clip.kind, clip.event_id, "video", "clip exceeds video_max_mb / max_s")
                return
            if clip.has_human and not self.m.capture_human:
                self.stats.withheld += 1
                self._record("media_withheld", event_kind=clip.kind, event_id=clip.event_id, media_kind="video",
                             reason="a person is visible and human image collection is disabled")
                return
            data = part.read_bytes()
            meta = self._meta(clip.kind, clip.event_id, "video", data, self.m.video_width, self.m.video_height,
                              round(duration, 2), clip.first_mono, clip.first_wall,
                              extra={"fps": self.m.video_fps, "frames": clip.frames_out,
                                     "source_frames": clip.frames_in, "codec": self.m.video_codec})
            self.store.commit(part, clip.media_id, "mp4", meta)
            part = None
            self.stats.videos += 1
            self._announce(self.store.read_meta(clip.media_id) or meta)
        except OSError as exc:
            self._error(clip.kind, clip.event_id, "video", f"finalize failed: {type(exc).__name__}")
        finally:
            if part is not None:
                try:
                    part.unlink()
                except OSError:
                    pass

    def _meta(self, event_kind: str, event_id: str, media_kind: str, data: bytes, width: int, height: int,
              duration: float | None, captured_mono: float, captured_wall: float,
              extra: dict[str, Any]) -> dict[str, Any]:
        ext = "jpg" if media_kind == "photo" else "mp4"
        from core.events import BOOT_ID

        return {"event_kind": event_kind, "event_id": event_id, "media_kind": media_kind,
                "content_type": CONTENT_TYPES[ext], "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "width": width, "height": height,
                "duration_s": duration, "captured_mono": round(captured_mono, 3),
                "captured_wall": captured_wall, "boot_id": BOOT_ID,
                "simulated": not self.cfg.actuators_live or self.cfg.vision.source != "camera", **extra}

    def _announce(self, meta: dict[str, Any]) -> None:
        keys = ("media_id", "event_kind", "event_id", "media_kind", "file", "content_type", "bytes", "sha256",
                "width", "height", "duration_s", "captured_mono", "captured_wall", "boot_id", "simulated",
                "fps", "frames", "source_frames")
        self._record("media_saved", **{k: meta.get(k) for k in keys if k in meta})
        self.store.mark_announced(str(meta["media_id"]))

    def _skip(self, kind: str, event_id: str, media_kind: str, reason: str) -> None:
        self.stats.skipped += 1
        self._record("media_skipped", event_kind=kind, event_id=event_id, media_kind=media_kind, reason=reason)

    def _error(self, kind: str, event_id: str, media_kind: str, reason: str) -> None:
        self.stats.errors += 1
        self._record("media_error", event_kind=kind, event_id=event_id, media_kind=media_kind, reason=reason)

    def _record(self, type_: str, **data: Any) -> None:
        try:
            self._rec.record(type_, **data)
        except Exception:
            log.exception("media event could not be recorded")
