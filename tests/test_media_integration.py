"""Stage 5E: controller <-> media recorder, and media under real-time load."""

from __future__ import annotations

import threading
import time

import pytest

from core.controller import Controller, State
from core.events import MemoryRecorder
from core.runtime import build_controller
from media.encoder import find_ffmpeg
from media.synthetic import scene
from vision.camera import MockFrameSource
from vision.detector import ScriptedDetector
from vision.types import Detection
from vision.worker import VisionWorker

from .helpers import BOAR, HUMAN, Harness, det, sim_cfg


class FakeMedia:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple] = []  # type: ignore[type-arg]
        self.fail = fail

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        if name in ("start", "stop", "trigger", "extend", "end"):
            def call(*args):  # type: ignore[no-untyped-def]
                self.calls.append((name, *args))
                if self.fail:
                    raise RuntimeError("media broken")
            return call
        raise AttributeError(name)

    def health(self):  # type: ignore[no-untyped-def]
        from hardware.interfaces import HealthStatus

        return HealthStatus(not self.fail, "ok" if not self.fail else "broken", {})

    def of(self, name: str) -> list[tuple]:  # type: ignore[type-arg]
        return [c for c in self.calls if c[0] == name]


def harness(clock, media, cfg=None):  # type: ignore[no-untyped-def]
    h = Harness(clock, cfg or sim_cfg(), start=False)
    h.ctrl = Controller(h.cfg, h.hw, h.vision, h.rec, clock=clock, media=media)
    h.ctrl.start()
    return h


def test_pir_alone_never_triggers_media(clock) -> None:  # type: ignore[no-untyped-def]
    media = FakeMedia()
    h = harness(clock, media)
    h.motion()
    h.frames(n=40)
    assert media.of("trigger") == [] and media.of("start")


def test_confirmed_animal_and_human_events_trigger_media_with_their_ids(clock) -> None:  # type: ignore[no-untyped-def]
    media = FakeMedia()
    h = harness(clock, media, sim_cfg(controller={"detecting_timeout_s": 20.0}))
    h.to_deterrence()
    eid = h.ctrl.episode.episode_id  # type: ignore[union-attr]
    h.frames(det(BOAR), n=5)
    h.frames(n=10)  # lost -> COOLDOWN
    triggers = media.of("trigger")
    assert triggers == [("trigger", "animal", eid, BOAR, triggers[0][4])]
    extends = [c for c in media.of("extend") if c[1] == eid]
    assert 1 <= len(extends) <= 6  # rate limited (~2/s), not once per frame
    assert ("end", eid) == media.of("end")[-1][:2]


def test_human_event_triggers_human_media(clock) -> None:  # type: ignore[no-untyped-def]
    media = FakeMedia()
    h = harness(clock, media, sim_cfg(deterrence={"enabled": False}, controller={"detecting_timeout_s": 20.0}))
    h.motion()
    h.frames(det(HUMAN, 0.9), n=3)
    h.frames(n=30)
    (trigger,) = media.of("trigger")
    hid = h.rec.of_type("human_detected")[0].data["human_episode_id"]
    assert trigger[1:3] == ("human", hid)
    assert ("end", hid) == media.of("end")[-1][:2]


def test_broken_media_never_disturbs_the_safety_logic(clock) -> None:  # type: ignore[no-untyped-def]
    media = FakeMedia(fail=True)
    h = harness(clock, media)
    h.to_deterrence()
    assert h.ctrl.state is State.DETERRENCE
    h.frames(n=10)
    assert h.ctrl.state is State.COOLDOWN and h.outputs_off()
    h.tick(6.0)  # periodic health includes media, but only as information
    assert h.ctrl.state is not State.FAULT
    assert h.ctrl.status()["health"]["media"]["ok"] is False


def test_camera_stays_on_in_cooldown_only_for_the_clip_post_roll(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(media={"enabled": True, "post_s": 2.0, "max_s": 30.0})  # cooldown_s = 5 (sim_cfg)
    h = harness(clock, FakeMedia(), cfg)
    h.to_deterrence()
    h.frames(n=10)  # lost -> COOLDOWN
    assert h.ctrl.state is State.COOLDOWN and h.vision.active  # post-roll frames for the clip
    assert h.outputs_off()
    h.tick(1.5, n=2)  # 3 s: past post_s, still inside the cooldown
    assert h.ctrl.state is State.COOLDOWN and not h.vision.active
    plain = Harness(clock)  # without media: camera off immediately, as before
    plain.to_deterrence()
    plain.frames(n=10)
    assert plain.ctrl.state is State.COOLDOWN and not plain.vision.active


@pytest.mark.skipif(find_ffmpeg(sim_cfg().media) is None, reason="ffmpeg not available")
def test_real_time_media_does_not_starve_the_control_loop(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Real control loop + real ffmpeg encoding of a clip while the boar is deterred."""
    heartbeat = 0.5
    cfg = sim_cfg(relay={"heartbeat_timeout_s": heartbeat}, controller={"loop_period_s": 0.02},
                  pir={"debounce_s": 0.0}, events={"directory": str(tmp_path / "logs")},
                  media={"enabled": True, "directory": str(tmp_path / "media"), "pre_s": 2.0, "post_s": 2.0,
                         "max_s": 10.0, "min_free_disk_mb": 0})
    t0 = time.monotonic()

    def script(_fid: int):  # type: ignore[no-untyped-def]
        return [Detection(BOAR, 0.9, (0.42, 0.38, 0.58, 0.62))] if time.monotonic() - t0 < 4.0 else []

    worker = VisionWorker(MockFrameSource(frame_interval_s=0.1, image_factory=lambda i: scene(i / 10)),
                          ScriptedDetector(script))
    rec = MemoryRecorder()
    ctrl = build_controller(cfg, recorder=rec, vision=worker)
    stamps: list[float] = []
    original = ctrl.tick

    def timed_tick() -> None:
        stamps.append(time.monotonic())
        original()

    ctrl.tick = timed_tick  # type: ignore[method-assign]
    th = threading.Thread(target=ctrl.run, daemon=True)
    th.start()
    time.sleep(0.3)
    ctrl._hw.pir._input.set_level(True)  # noqa: SLF001
    end = time.monotonic() + 25
    while time.monotonic() < end and len(rec.of_type("media_saved")) < 2:
        time.sleep(0.2)
    ctrl.request_stop()
    th.join(20)
    kinds = sorted(e.data["media_kind"] for e in rec.of_type("media_saved"))
    assert kinds == ["photo", "video"], [e.data for e in rec.of_type("media_skipped") + rec.of_type("media_error")]
    assert rec.of_type("deterrence_started")
    gaps = sorted(b - a for a, b in zip(stamps, stamps[1:]))
    assert gaps[-1] < heartbeat / 2, f"worst loop gap {gaps[-1]:.3f}s"
    assert gaps[int(len(gaps) * 0.95)] < heartbeat / 4
    assert not any(e.data.get("reason") == "heartbeat lost" for e in rec.of_type("deterrence_stopped"))
    assert not rec.of_type("loop_stall")
