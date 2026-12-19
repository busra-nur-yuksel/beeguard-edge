"""Stage 5E.3: media upload lane of the cloud bridge (in-memory backend)."""

from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path

import pytest

from bridge.client import DeviceApiClient
from bridge.media_uploader import MediaUploader
from bridge.queue import OutboxQueue
from bridge.runner import Bridge
from bridge.source import EventLogReader
from bridge.timebase import TimeBase
from core.events import BOOT_ID, JsonlRecorder
from media.store import MediaStore, new_media_id

from .fake_backend import DEVICE_ID, DEVICE_KEY, FakeBackend
from .helpers import sim_cfg

JPEG = b"\xff\xd8\xff\xe0" + b"\x22" * 300 + b"\xff\xd9"


class Setup:
    def __init__(self, tmp: Path, **bridge_kw) -> None:  # type: ignore[no-untyped-def]
        share = bridge_kw.pop("share_images", False)
        self.cfg = sim_cfg(events={"directory": str(tmp / "logs")},
                           bridge={"upload_media": True, **bridge_kw},
                           human_safety={"share_images": share},
                           media={"enabled": True, "directory": str(tmp / "media")})
        self.tmp = tmp
        self.rec = JsonlRecorder(tmp / "logs")
        self.store = MediaStore(tmp / "media", max_bytes=10**9, min_free_bytes=0,
                                retention_s={"animal": 1e9, "human": 1e9})
        self.backend = FakeBackend()
        self.queue = OutboxQueue(tmp / "q.sqlite3", clock=lambda: self.now)
        self.now = 1000.0
        tb = TimeBase(BOOT_ID, synced=lambda: True)
        client = DeviceApiClient("http://b.test", DEVICE_ID, DEVICE_KEY, transport=self.backend.transport())
        media_client = DeviceApiClient("http://b.test", DEVICE_ID, DEVICE_KEY, transport=self.backend.transport())
        self.bridge = Bridge(self.cfg, client, self.queue, EventLogReader(tmp / "logs"), tb, tmp / "status.json")
        self.up = MediaUploader(self.cfg, media_client, self.queue, tb, tmp / "media", store=self.store)

    def event(self, eid: str = "a-run-1", kind: str = "animal") -> None:
        if kind == "animal":
            self.rec.record("target_confirmed", episode_id=eid, label="bear", confidence=0.9)
        else:
            self.rec.record("human_detected", human_episode_id=eid, confidence=0.9, during_deterrence=False)

    def media(self, eid: str = "a-run-1", kind: str = "animal", data: bytes = JPEG, file: str | None = None) -> str:
        mid = new_media_id()
        part = self.store.part_path(mid, "jpg")
        part.write_bytes(data)
        meta = {"event_kind": kind, "event_id": eid, "media_kind": "photo", "content_type": "image/jpeg",
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "width": 640, "height": 480,
                "captured_mono": time.monotonic(), "boot_id": BOOT_ID}
        self.store.commit(part, mid, "jpg", meta)
        self.rec.record("media_saved", media_id=mid, file=file or f"{mid}.jpg", **meta)
        return mid

    def settle(self) -> None:
        self.rec.close()
        self.rec = JsonlRecorder(self.tmp / "logs")  # a new run of the controller keeps writing

    def pump(self, n: int = 3) -> None:
        self.settle()
        for _ in range(n):
            self.bridge.ingest()
            self.bridge.flush()
            self.up.step()

    def later(self, seconds: float = 3600.0) -> None:
        self.now += seconds


def test_photo_is_uploaded_after_its_event_and_deleted_locally(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    mid = s.media()
    s.pump()
    assert s.backend.media[mid]["status"] == "ready" and s.backend.media[mid]["data"] == JPEG
    calls = [c for c in s.backend.calls if c[0] == "POST"]
    assert calls.index(("POST", "/threats")) < calls.index(("POST", "/media"))  # event first
    assert not (tmp_path / "media" / f"{mid}.jpg").exists()  # keep_uploaded = false
    assert s.queue.size() == 0


def test_media_waits_while_the_event_is_not_delivered(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    mid = s.media()
    s.backend.mode = "down"
    s.pump()
    assert s.backend.uploads == [] and (tmp_path / "media" / f"{mid}.jpg").exists()
    s.backend.mode = "ok"
    s.later()
    s.pump()
    assert s.backend.uploads == [mid]


def test_connection_lost_mid_upload_is_retried(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    mid = s.media()
    s.backend.media_mode = "drop"
    s.pump()
    assert s.backend.uploads == [] and (tmp_path / "media" / f"{mid}.jpg").exists()
    s.backend.media_mode = "ok"
    s.later()
    s.pump()
    assert s.backend.uploads == [mid]


def test_crash_after_upload_before_ack_does_not_duplicate(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    mid = s.media()
    s.settle()
    s.bridge.ingest()
    s.bridge.flush()
    monkeypatch.setattr(OutboxQueue, "done", lambda self, op_id: (_ for _ in ()).throw(SystemExit("killed")))
    with pytest.raises(SystemExit):
        s.up.step()
    monkeypatch.undo()
    s.up.step()  # restarted bridge: same media id -> backend answers "already there"
    assert s.backend.uploads == [mid] and s.queue.size() == 0


def test_corrupt_missing_and_traversal_files_are_failed_not_uploaded(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    corrupt = s.media()
    (tmp_path / "media" / f"{corrupt}.jpg").write_bytes(JPEG[:-10] + b"tampered!!")
    missing = s.media()
    (tmp_path / "media" / f"{missing}.jpg").unlink()
    (tmp_path / "secret.jpg").write_bytes(JPEG)
    sneaky = s.media(file="../secret.jpg")
    s.pump(5)
    assert s.backend.uploads == []
    assert set(s.backend.failed_reports) == {corrupt, missing, sneaky}
    assert s.queue.counter("media_corrupt") == 1 and s.queue.counter("media_missing") == 2


def test_rejected_content_is_dropped_and_reported(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    mid = s.media()
    s.backend.media_mode = "reject"
    s.pump()
    assert s.queue.size() == 0 and s.queue.counter("media_rejected") == 1
    assert s.backend.failed_reports == [mid]


def test_transfer_permissions_are_separate(tmp_path) -> None:  # type: ignore[no-untyped-def]
    off = Setup(tmp_path / "off", upload_media=False)
    off.event()
    off.media()
    off.event("h-run-2", "human")
    off.media("h-run-2", "human")
    off.pump()
    assert off.backend.uploads == []  # neither animal (upload_media) nor human (share_images)
    human_only = Setup(tmp_path / "human", upload_media=False, share_images=True)
    human_only.event("h-run-2", "human")
    hid = human_only.media("h-run-2", "human")
    human_only.pump()
    assert human_only.backend.uploads == [hid]
    assert human_only.backend.media[hid]["event"] == "h-run-2"


def test_media_never_overtakes_event_operations(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Setup(tmp_path)
    s.event()
    s.media()
    s.settle()
    s.bridge.ingest()  # threat create + media op queued, nothing sent yet
    assert s.up.step() is False  # event lane has due work: media waits
    s.bridge.flush()
    assert s.up.step() is True


def test_bridge_without_media_permissions_builds_no_uploader(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import bridge_main

    cfg = sim_cfg(bridge={"enabled": True, "credentials_file": str(tmp_path / "c.json"),
                          "queue_path": str(tmp_path / "q.sqlite3")},
                  telemetry={"status_file": str(tmp_path / "s.json")})
    (tmp_path / "c.json").write_text('{"deviceId": "d", "deviceKey": "k"}', encoding="utf-8")
    b = bridge_main.build_bridge(cfg)
    assert b.media is None
    b.queue.close()


def test_device_key_never_logged_during_media_failures(tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.DEBUG)
    s = Setup(tmp_path)
    s.event()
    s.media()
    s.backend.media_mode = "drop"
    s.pump()
    s.backend.media_mode = "reject"
    s.later()
    s.pump()
    assert DEVICE_KEY not in caplog.text
