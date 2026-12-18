"""Wires config -> hardware, vision feed, event recorder and controller."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from config import DEFAULT_CONFIG_PATH, BeeGuardConfig
from core.controller import Controller
from core.events import EventRecorder, JsonlRecorder
from hardware.factory import build_hardware
from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.camera import FrameSource, MockFrameSource
from vision.detector import Detector, NullDetector
from vision.worker import VisionFeed, VisionWorker

PROJECT_ROOT = DEFAULT_CONFIG_PATH.parent.parent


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
    return JsonlRecorder(directory, max_queue=cfg.events.max_queue, clock=clock)


def make_vision(
    cfg: BeeGuardConfig,
    *,
    source: FrameSource | None = None,
    detector: Detector | None = None,
    clock: Clock = DEFAULT_CLOCK,
) -> VisionFeed:
    if cfg.vision.source != "mock":  # validated in config; camera/video in Stage 3
        raise ValueError(f"vision source {cfg.vision.source!r} not available yet")
    return VisionWorker(
        source or MockFrameSource(frame_interval_s=0.1, clock=clock),
        detector or NullDetector(),
        clock=clock,
    )


def build_controller(
    cfg: BeeGuardConfig,
    *,
    recorder: EventRecorder | None = None,
    vision: VisionFeed | None = None,
    clock: Clock = DEFAULT_CLOCK,
) -> Controller:
    hardware = build_hardware(cfg, clock=clock)
    return Controller(
        cfg,
        hardware,
        vision if vision is not None else make_vision(cfg, clock=clock),
        recorder if recorder is not None else make_recorder(cfg, clock),
        clock=clock,
    )
