"""Wires config -> hardware, vision feed, event recorder and controller."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from config import PROJECT_ROOT, BeeGuardConfig, resolve_path
from core.controller import Controller
from core.events import EventRecorder, JsonlRecorder
from core.persist import FileStateStore, MemoryStateStore, StateStore
from core.sdnotify import SystemdNotifier
from core.status_file import StatusFileWriter
from hardware.factory import build_hardware
from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.camera import (
    FrameSource,
    ImageFolderSource,
    MockFrameSource,
    Picamera2Source,
    VideoFileSource,
)
from vision.detector import (
    Detector,
    NullDetector,
    SafetyDetector,
    YoloHumanDetector,
    YoloWildlifeDetector,
    set_inference_threads,
)
from vision.quality import FrameQualityChecker
from vision.worker import VisionFeed, VisionWorker


class NullRecorder:
    def record(self, type: str, **data: Any) -> None:
        pass

    def close(self) -> None:
        pass


def make_recorder(cfg: BeeGuardConfig, clock: Clock = DEFAULT_CLOCK) -> EventRecorder:
    if not cfg.events.enabled:
        return NullRecorder()
    directory = Path(cfg.events.directory)
    if not directory.is_absolute():
        directory = PROJECT_ROOT / directory
    e = cfg.events
    return JsonlRecorder(
        directory,
        max_queue=e.max_queue,
        max_file_mb=e.max_file_mb,
        max_total_mb=e.max_total_mb,
        retention_days=e.retention_days,
        clock=clock,
    )


def make_state_store(cfg: BeeGuardConfig) -> StateStore:
    if not cfg.persistence.enabled:
        return MemoryStateStore()
    return FileStateStore(resolve_path(cfg.persistence.state_file))


def make_source(cfg: BeeGuardConfig, clock: Clock = DEFAULT_CLOCK) -> FrameSource:
    v = cfg.vision
    if v.source == "camera":
        c = v.camera
        return Picamera2Source(
            width=c.width,
            height=c.height,
            fps=c.fps,
            sensor_size=(c.sensor_width, c.sensor_height),
            capture_timeout_s=c.capture_timeout_s,
            camera_index=c.camera_index,
            tuning_file=c.tuning_file,
            max_timestamp_age_s=c.max_timestamp_age_s,
            clock=clock,
        )
    if v.source == "video":
        return VideoFileSource(
            resolve_path(v.video.path), loop=v.video.loop, realtime=v.video.realtime, clock=clock
        )
    if v.source == "images":
        return ImageFolderSource(
            resolve_path(v.images.directory),
            loop=v.images.loop,
            interval_s=v.images.interval_s,
            clock=clock,
        )
    return MockFrameSource(frame_interval_s=0.1, clock=clock)


def make_detector(cfg: BeeGuardConfig, clock: Clock = DEFAULT_CLOCK) -> Detector:
    """Load the configured models (verifies class tables; raises DetectorError)."""
    v = cfg.vision
    if v.detector == "none":
        return NullDetector()
    set_inference_threads(v.inference_threads)
    wildlife = YoloWildlifeDetector(v.wildlife_model, resolve_path(v.wildlife_model.path))
    human = None
    if v.human_model.enabled:
        human = YoloHumanDetector(v.human_model, resolve_path(v.human_model.path))
    if v.warmup:
        # Before the controller starts: the first inference can take tens of
        # seconds and would otherwise make the first real frames look stale.
        for name, model in (("wildlife", wildlife), ("human", human)):
            if model is not None:
                logging.getLogger(__name__).info("%s model warm-up: %.2fs", name, model.warmup())
    return SafetyDetector(
        wildlife, human, mode=v.human_model.mode, gate_hold_s=v.human_model.gate_hold_s, clock=clock
    )


def make_quality(cfg: BeeGuardConfig) -> FrameQualityChecker | None:
    v = cfg.vision
    if not v.quality.enabled or v.source == "mock":
        return None  # mock frames carry no image
    expected = (v.camera.width, v.camera.height) if v.source == "camera" else None
    return FrameQualityChecker(v.quality, expected)


def make_vision(
    cfg: BeeGuardConfig,
    *,
    source: FrameSource | None = None,
    detector: Detector | None = None,
    clock: Clock = DEFAULT_CLOCK,
) -> VisionFeed:
    return VisionWorker(
        source if source is not None else make_source(cfg, clock),
        detector if detector is not None else make_detector(cfg, clock),
        quality=make_quality(cfg),
        idle_probe_s=cfg.vision.idle_probe_s if cfg.vision.source == "camera" else 0.0,
        stall_timeout_s=cfg.vision.stall_timeout_s,
        clock=clock,
    )


def build_controller(
    cfg: BeeGuardConfig,
    *,
    recorder: EventRecorder | None = None,
    vision: VisionFeed | None = None,
    state_store: StateStore | None = None,
    notifier: SystemdNotifier | None = None,
    status_writer: StatusFileWriter | None = None,
    clock: Clock = DEFAULT_CLOCK,
) -> Controller:
    # Models load first: if a model file is missing or its classes do not
    # match, nothing has claimed any GPIO pin yet.
    feed = vision if vision is not None else make_vision(cfg, clock=clock)
    hardware = build_hardware(cfg, clock=clock)
    rec = recorder if recorder is not None else make_recorder(cfg, clock)
    media = make_media(cfg, rec)
    if media is not None and isinstance(feed, VisionWorker):
        feed.on_frame = media.offer  # frames of the camera's single owner (no second camera open)
    return Controller(
        cfg,
        hardware,
        feed,
        rec,
        clock=clock,
        state_store=state_store if state_store is not None else make_state_store(cfg),
        notifier=notifier,
        status_writer=status_writer if status_writer is not None else make_status_writer(cfg),
        media=media,
    )


def make_media(cfg: BeeGuardConfig, recorder: EventRecorder):  # type: ignore[no-untyped-def]
    """Event photos/clips (``[media] enabled``); None when disabled."""
    if not cfg.media.enabled:
        return None
    from media.recorder import MediaRecorder
    from media.store import MediaStore

    m = cfg.media
    store = MediaStore(
        resolve_path(m.directory),
        max_bytes=int(m.max_storage_mb * 2**20),
        min_free_bytes=int(m.min_free_disk_mb * 2**20),
        retention_s={"animal": m.retention_animal_days * 86400, "human": m.retention_human_days * 86400},
    )
    return MediaRecorder(cfg, store, recorder)


def make_status_writer(cfg: BeeGuardConfig) -> StatusFileWriter | None:
    """Status snapshot for the cloud bridge (``telemetry.status_file``; "" = off)."""
    if not cfg.telemetry.status_file:
        return None
    return StatusFileWriter(resolve_path(cfg.telemetry.status_file))
