"""Stage 5E.1/5E.2: event photos and clips (real ffmpeg via imageio-ffmpeg)."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from core.events import MemoryRecorder
from media.encoder import find_ffmpeg
from media.mp4 import mp4_duration_s, valid_jpeg, valid_mp4
from media.recorder import MediaRecorder
from media.ring import BufferedFrame, FrameRing
from media.store import MediaStore, new_media_id, safe_media_path
from media.synthetic import scene
from vision.types import Detection, Frame, VisionResult

from .helpers import BOAR, HUMAN, sim_cfg

FFMPEG = find_ffmpeg(sim_cfg().media)
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not available (pip install imageio-ffmpeg)")


class Clock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make(tmp_path: Path, clock: Clock, writer_factory=None, ffmpeg=None, store_kw=None, **media):  # type: ignore[no-untyped-def]
    cfg = sim_cfg(media={"enabled": True, "pre_s": 2.0, "post_s": 3.0, "max_s": 10.0, "min_interval_s": 60.0,
                         **media})
    rec = MemoryRecorder()
    store = MediaStore(tmp_path / "media", max_bytes=int(50 * 2**20), min_free_bytes=0,
                       retention_s={"animal": 30 * 86400, "human": 7 * 86400}, **(store_kw or {}))
    kw = {}
    if writer_factory is not None:
        kw["writer_factory"] = writer_factory
    m = MediaRecorder(cfg, store, rec, clock=clock, ffmpeg=ffmpeg if ffmpeg is not None else FFMPEG, **kw)
    return m, rec, store


def feed(m: MediaRecorder, clock: Clock, seconds: float, labels=(BOAR,), fps: float = 10.0, blur: bool = False,
         start_id: int = 0) -> int:  # type: ignore[no-untyped-def]
    n = int(seconds * fps)
    for i in range(n):
        clock.t += 1.0 / fps
        dets = tuple(Detection(lbl, 0.9, (0.3, 0.3, 0.6, 0.7)) for lbl in labels)
        frame = Frame(start_id + i, clock.t, scene(clock.t, blur=blur), time.time())
        m._on_frame(frame, VisionResult(start_id + i, clock.t, clock.t, True, dets))  # noqa: SLF001
        m._drain_commands()  # noqa: SLF001
        m._tick(clock.t)  # noqa: SLF001
    return start_id + n


def saved(rec: MemoryRecorder, kind: str | None = None) -> list[dict]:  # type: ignore[type-arg]
    out = [e.data for e in rec.of_type("media_saved")]
    return [d for d in out if kind is None or d["media_kind"] == kind]


# ---- building blocks ---------------------------------------------------------------------------


def test_ring_buffer_is_bounded_by_frames_and_bytes() -> None:
    ring = FrameRing(max_frames=5, max_bytes=1000)
    for i in range(10):
        ring.push(BufferedFrame(i, float(i), 0.0, b"x" * 100, 1, 1, 0.0))
    assert len(ring) == 5 and ring.bytes == 500
    for i in range(10, 13):
        ring.push(BufferedFrame(i, float(i), 0.0, b"x" * 400, 1, 1, 0.0))
    assert ring.bytes <= 1000 and [f.frame_id for f in ring.since(0)][-1] == 12
    ring.push(BufferedFrame(99, 99.0, 0.0, b"x" * 5000, 1, 1, 0.0))  # larger than the budget
    assert ring.bytes <= 1000


def test_safe_media_path_rejects_traversal(tmp_path) -> None:  # type: ignore[no-untyped-def]
    mid = new_media_id()
    assert safe_media_path(tmp_path, f"{mid}.jpg") == (tmp_path / f"{mid}.jpg").resolve()
    for bad in ("../x.jpg", f"..\\{mid}.jpg", f"{mid}.exe", "/etc/passwd", f"sub/{mid}.mp4", "", None):
        assert safe_media_path(tmp_path, bad) is None  # type: ignore[arg-type]


def test_store_refuses_when_full_and_cleans_partials(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = MediaStore(tmp_path, max_bytes=1000, min_free_bytes=0, retention_s={"animal": 10, "human": 5})
    (tmp_path / "m-old.mp4.part").write_bytes(b"x")
    assert store.cleanup_partials() == 1
    assert store.can_store(500) == (True, "")
    (tmp_path / f"{new_media_id()}.jpg").write_bytes(b"x" * 900)
    assert store.can_store(500) == (False, "media storage limit reached")
    low = MediaStore(tmp_path, max_bytes=10**9, min_free_bytes=10**6, retention_s={"animal": 1, "human": 1},
                     disk_free=lambda p: 10)
    assert low.can_store(1) == (False, "disk almost full")


def test_retention_is_per_kind(tmp_path) -> None:  # type: ignore[no-untyped-def]
    wall = Clock(1000.0)
    store = MediaStore(tmp_path, max_bytes=10**9, min_free_bytes=0, retention_s={"animal": 100, "human": 10},
                       wall=wall)
    ids = {}
    for kind in ("animal", "human"):
        mid = new_media_id()
        part = store.part_path(mid, "jpg")
        part.write_bytes(b"\xff\xd8\xff..\xff\xd9")
        store.commit(part, mid, "jpg", {"event_kind": kind})
        ids[kind] = mid
    wall.t += 50
    assert store.prune_expired() == [ids["human"]]
    assert (tmp_path / f"{ids['animal']}.jpg").exists() and not (tmp_path / f"{ids['human']}.json").exists()


@needs_ffmpeg
def test_mp4_check_accepts_real_clips_and_rejects_truncated(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock)
    m.trigger("animal", "a-x-1", BOAR, clock.t)
    m._drain_commands()  # noqa: SLF001
    feed(m, clock, 6.0)
    (video,) = saved(rec, "video")
    data = (store.dir / video["file"]).read_bytes()
    assert mp4_duration_s(data) == pytest.approx(video["duration_s"], abs=0.2)
    assert mp4_duration_s(data[: len(data) // 2]) is None
    assert mp4_duration_s(b"not a video at all") is None


# ---- photos and clips -------------------------------------------------------------------------


@needs_ffmpeg
def test_animal_event_gets_one_photo_and_one_clip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock)
    nid = feed(m, clock, 2.0)  # pre-event frames (camera woken by PIR)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    m.trigger("animal", "a-run-1", BOAR, clock.t)  # re-confirmation: no new media
    nid = feed(m, clock, 2.0, start_id=nid)
    m.extend("a-run-1", clock.t)
    feed(m, clock, 5.0, start_id=nid)  # post-roll 3 s after the last activity
    (photo,) = saved(rec, "photo")
    (video,) = saved(rec, "video")
    for item in (photo, video):
        assert item["event_kind"] == "animal" and item["event_id"] == "a-run-1"
        data = (store.dir / item["file"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == item["sha256"] and len(data) == item["bytes"]
        assert item["simulated"] is True
    assert valid_jpeg((store.dir / photo["file"]).read_bytes()) and photo["content_type"] == "image/jpeg"
    assert video["content_type"] == "video/mp4" and video["fps"] == 10
    # 2 s pre-roll + 2 s event + 3 s post-roll (+ frame rounding)
    assert 6.0 <= video["duration_s"] <= 8.0
    assert valid_mp4(store.dir / video["file"]) is not None
    assert not list(store.dir.glob("*.part"))
    meta = json.loads((store.dir / f"{video['media_id']}.json").read_text(encoding="utf-8"))
    assert meta["announced"] is True


@needs_ffmpeg
def test_clip_never_exceeds_max_duration(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, _ = make(tmp_path, clock)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    nid = 0
    for _ in range(30):  # the animal stays for 15 s, activity keeps extending
        nid = feed(m, clock, 0.5, start_id=nid)
        m.extend("a-run-1", clock.t)
    feed(m, clock, 5.0, start_id=nid)
    (video,) = saved(rec, "video")
    assert video["duration_s"] <= 10.0 + 0.2  # max_s (pre-roll counts)


@needs_ffmpeg
def test_new_events_are_rate_limited(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, _ = make(tmp_path, clock)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    nid = feed(m, clock, 6.0)
    m.trigger("animal", "a-run-2", BOAR, clock.t)  # 6 s later, min_interval_s = 60
    feed(m, clock, 6.0, start_id=nid)
    assert len(saved(rec)) == 2  # photo + clip of the first event only
    assert any("rate limited" in e.data["reason"] for e in rec.of_type("media_skipped"))


@needs_ffmpeg
def test_blurry_frames_give_no_photo(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, _ = make(tmp_path, clock, photo_min_sharpness=50.0)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    feed(m, clock, 6.0, blur=True)
    assert saved(rec, "photo") == []
    assert any(e.data["reason"] == "no sharp qualifying frame" for e in rec.of_type("media_skipped"))


@needs_ffmpeg
def test_no_frames_means_no_clip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    m._drain_commands()  # noqa: SLF001
    for _ in range(10):  # camera fault: nothing arrives
        clock.t += 1.0
        m._tick(clock.t)  # noqa: SLF001
    assert saved(rec) == []
    assert any("no frames" in e.data["reason"] for e in rec.of_type("media_skipped"))
    assert not list(store.dir.glob("*.part"))


# ---- privacy -----------------------------------------------------------------------------------


@needs_ffmpeg
def test_human_media_is_not_collected_by_default(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock)
    m.trigger("human", "h-run-1", None, clock.t)
    feed(m, clock, 6.0, labels=(HUMAN,))
    assert saved(rec) == [] and not list(store.dir.glob("m-*"))
    assert any("capture_human" in e.data["reason"] for e in rec.of_type("media_skipped"))


@needs_ffmpeg
def test_animal_clip_showing_a_person_is_withheld_by_default(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    nid = feed(m, clock, 1.0, labels=(BOAR,))
    feed(m, clock, 5.0, labels=(BOAR, HUMAN), start_id=nid)
    assert saved(rec, "video") == []
    assert rec.of_type("media_withheld")
    photos = saved(rec, "photo")  # a photo, if any, never shows the person
    assert all(p["event_kind"] == "animal" for p in photos)
    assert not list(store.dir.glob("*.mp4*"))


@needs_ffmpeg
def test_human_and_animal_together_get_separate_media(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, _ = make(tmp_path, clock, capture_human=True)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    m.trigger("human", "h-run-2", None, clock.t)
    feed(m, clock, 6.0, labels=(BOAR, HUMAN))
    by_event = {}
    for item in saved(rec):
        by_event.setdefault((item["event_kind"], item["event_id"]), set()).add(item["media_kind"])
    assert by_event == {("animal", "a-run-1"): {"photo", "video"}, ("human", "h-run-2"): {"photo", "video"}}


# ---- failures ----------------------------------------------------------------------------------


def test_missing_encoder_still_takes_photos(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, _ = make(tmp_path, clock, ffmpeg="")  # no ffmpeg found
    assert m.health().ok is False or not m.video_available
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    feed(m, clock, 3.0)
    assert len(saved(rec, "photo")) == 1 and saved(rec, "video") == []
    assert any("encoder" in e.data["reason"] for e in rec.of_type("media_skipped"))


class BrokenWriter:
    def __init__(self, part: Path) -> None:
        self.part = part
        part.write_bytes(b"\x00\x00partial")

    def write(self, jpeg: bytes) -> bool:
        return False  # pipe broke (encoder crashed)

    def close(self, timeout_s: float = 60.0) -> tuple[bool, str]:
        return False, "encoder exit 1"


def test_encoder_crash_leaves_no_partial_file(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock, writer_factory=BrokenWriter)
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    feed(m, clock, 6.0)
    assert saved(rec, "video") == [] and rec.of_type("media_error")
    assert not list(store.dir.glob("*.part"))
    assert len(saved(rec, "photo")) == 1  # the photo is independent of the clip


def test_storage_full_refuses_new_media(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock, store_kw={"disk_free": lambda p: 0})
    m.store.min_free_bytes = 1
    m.trigger("animal", "a-run-1", BOAR, clock.t)
    feed(m, clock, 6.0)
    assert saved(rec) == []
    assert {e.data["reason"] for e in rec.of_type("media_skipped")} == {"disk almost full"}


def test_restart_recovers_unannounced_media_and_drops_partials(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, rec, store = make(tmp_path, clock)
    mid = new_media_id()
    part = store.part_path(mid, "jpg")
    part.write_bytes(b"\xff\xd8\xff..\xff\xd9")
    store.commit(part, mid, "jpg", {"event_kind": "animal", "event_id": "a-1-1", "media_kind": "photo",
                                     "content_type": "image/jpeg", "bytes": 7, "sha256": "x"})
    (store.dir / f"{new_media_id()}.mp4.part").write_bytes(b"half a video")
    m.start()
    m.stop()
    assert [d["media_id"] for d in saved(rec)] == [mid]  # announced after the "crash"
    assert not list(store.dir.glob("*.part")) and rec.of_type("media_error")


def test_offer_never_blocks_the_vision_worker(tmp_path) -> None:  # type: ignore[no-untyped-def]
    clock = Clock()
    m, _, _ = make(tmp_path, clock, frame_queue=2)  # thread not started: nothing consumes
    frame = Frame(1, clock.t, scene(0.0), time.time())
    result = VisionResult(1, clock.t, clock.t, True, (Detection(BOAR, 0.9, (0, 0, 1, 1)),))
    t0 = time.perf_counter()
    for _ in range(500):
        m.offer(frame, result)
    assert time.perf_counter() - t0 < 0.1
    assert m.stats.frames_dropped == 498
