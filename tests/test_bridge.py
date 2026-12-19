"""Stage 5B: cloud bridge (separate process) against an in-memory backend."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

from bridge.client import DeviceApiClient
from bridge.mapping import Op
from bridge.queue import OutboxQueue
from bridge.runner import Bridge
from bridge.source import EventLogReader
from bridge.timebase import TimeBase
from core.controller import Controller, State
from core.events import BOOT_ID, JsonlRecorder, MultiRecorder

from .fake_backend import DEVICE_ID, DEVICE_KEY, FakeBackend
from .helpers import BOAR, HUMAN, Harness, det, sim_cfg

WALL0 = 1_800_000_000.0


class World:
    """Controller (fake clock, mock hardware) + bridge sharing a log directory."""

    def __init__(self, clock, tmp_path: Path, cfg=None, synced: bool | None = True, **bridge_cfg) -> None:  # type: ignore[no-untyped-def]
        self.clock = clock
        self.tmp = tmp_path
        self.logs = tmp_path / "logs"
        self.cfg = cfg or sim_cfg(events={"directory": str(self.logs)}, bridge=bridge_cfg)
        self.h = Harness(clock, self.cfg, start=False)
        self.jsonl = JsonlRecorder(self.logs, clock=clock)
        self.h.ctrl = Controller(self.cfg, self.h.hw, self.h.vision, MultiRecorder(self.h.rec, self.jsonl), clock=clock)
        self.h.ctrl.start()
        self.backend = FakeBackend()
        self.synced = synced
        self.status_path = tmp_path / "status.json"
        self.bridge = self.make_bridge()

    def make_bridge(self) -> Bridge:
        client = DeviceApiClient("http://backend.test", DEVICE_ID, DEVICE_KEY, transport=self.backend.transport())
        queue = OutboxQueue(self.tmp / "queue.sqlite3", self.cfg.bridge.queue_max_ops, clock=self.wall)
        tb = TimeBase(BOOT_ID, synced=lambda: self.synced, mono=self.clock, wall=self.wall)
        return Bridge(self.cfg, client, queue, EventLogReader(self.logs), tb, self.status_path,
                      mono=self.clock, wall=self.wall)

    def wall(self) -> float:
        return WALL0 + self.clock()

    def settle(self) -> None:
        """Wait until the JSONL writer thread has written everything recorded so far."""
        expected = len(self.h.rec.events)
        end = time.monotonic() + 3
        while time.monotonic() < end:
            n = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in self.logs.glob("events-*.jsonl"))
            if n >= expected:
                return
            time.sleep(0.01)
        raise AssertionError("event writer did not catch up")

    def pump(self, n: int = 3) -> None:
        self.settle()
        for _ in range(n):
            self.bridge.ingest()
            self.bridge.flush()

    def threat(self) -> dict:  # type: ignore[type-arg]
        (rec,) = self.backend.threats.values()
        return rec


# ---- delivery -----------------------------------------------------------------------------------


def test_threat_lifecycle_reaches_the_backend_once_and_in_order(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.h.to_deterrence()
    w.h.frames(n=10)  # target lost -> COOLDOWN
    w.pump()
    t = w.threat()
    assert t["animalClass"] == BOAR and t["status"] == "resolved"
    assert t["deterrenceApplied"] is True and t["deterrenceMethod"] == "light_sound"
    assert t["deterrenceResult"] == "no_longer_visible"
    posts = [c for c in w.backend.calls if c == ("POST", "/threats")]
    assert len(posts) == 1 and w.backend.calls.index(posts[0]) < w.backend.calls.index(("PATCH", f"/threats/{t['externalEventId']}"))
    assert w.bridge.queue.size() == 0


def test_original_detection_time_is_kept(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.h.to_tracking()
    confirmed_mono = w.h.rec.of_type("target_confirmed")[0].mono
    w.backend.mode = "down"
    w.pump()
    clock.advance(500)  # delivered much later
    w.backend.mode = "ok"
    w.bridge.queue._clock = lambda: float("inf")  # noqa: SLF001  (skip the backoff wait)
    w.pump()
    from bridge.timebase import iso

    assert w.threat()["detectedAt"] == iso(WALL0 + confirmed_mono)


def test_outage_queues_and_recovers_without_duplicates(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.backend.mode = "down"
    w.h.to_deterrence()
    w.h.frames(n=10)
    w.pump()
    assert w.backend.threats == {} and w.bridge.queue.size() >= 2
    assert w.h.ctrl.state is State.COOLDOWN  # local protection never waited for the network
    w.backend.mode = "ok"
    w.bridge.queue._clock = lambda: float("inf")  # noqa: SLF001
    w.pump(5)
    assert len(w.backend.threats) == 1 and w.backend.creates == 1
    assert w.threat()["status"] == "resolved"


def test_backoff_grows_exponentially_and_is_capped(tmp_path) -> None:  # type: ignore[no-untyped-def]
    q = OutboxQueue(tmp_path / "q.sqlite3", max_backoff_s=60.0, clock=lambda: 0.0)
    q.add([Op("threat", "create", "a-1", {"x": 1})])
    item = q.due()[0]
    delays = [q.retry_later(item.id, attempts) for attempts in range(6)]
    assert delays == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0]


@pytest.mark.parametrize("mode", ["500", "429", "401"])
def test_transient_backend_errors_keep_the_data(clock, tmp_path, mode) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.backend.mode = mode
    w.h.to_tracking()
    w.pump()
    assert w.bridge.queue.size() >= 1 and w.backend.threats == {}
    w.backend.mode = "ok"
    w.bridge.queue._clock = lambda: float("inf")  # noqa: SLF001
    w.pump()
    assert len(w.backend.threats) == 1


def test_rejected_data_is_dropped_and_counted(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.backend.mode = "422"
    w.h.to_tracking()
    w.pump()
    assert w.bridge.queue.size() == 0
    assert w.bridge.queue.counter("dropped_rejected") >= 1


def test_unpaired_device_retries_until_paired(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.backend.mode = "unpaired"
    w.h.to_tracking()
    w.pump()
    assert w.bridge.queue.size() >= 1
    w.backend.mode = "ok"
    w.bridge.queue._clock = lambda: float("inf")  # noqa: SLF001
    w.pump()
    assert len(w.backend.threats) == 1


def test_bridge_restart_resumes_without_resending(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.h.to_deterrence()
    w.h.frames(n=10)
    w.pump()
    calls = len(w.backend.calls)
    w.bridge.queue.close()
    w.bridge = w.make_bridge()  # new process: position comes from the queue database
    w.pump()
    assert len(w.backend.calls) == calls


def test_crash_between_send_and_ack_is_harmless(clock, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.h.to_tracking()
    w.settle()
    w.bridge.ingest()
    monkeypatch.setattr(OutboxQueue, "done", lambda self, op_id: (_ for _ in ()).throw(SystemExit("killed")))
    with pytest.raises(SystemExit):
        w.bridge.flush()  # the create reached the backend, the process died before deleting it
    monkeypatch.undo()
    w.bridge.queue.close()
    w.bridge = w.make_bridge()
    w.pump()
    assert w.backend.creates == 1 and len(w.backend.threats) == 1  # idempotent on externalEventId


def test_waiting_for_ntp_sends_nothing_but_heartbeats(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path, synced=False)
    w.h.to_tracking()
    w.pump()
    assert w.backend.threats == {} and w.bridge.queue.size() >= 1
    assert w.bridge.heartbeat(force=True) is True  # liveness does not need the wall clock
    w.synced = True
    w.bridge.queue._clock = lambda: float("inf")  # noqa: SLF001
    w.pump()
    assert len(w.backend.threats) == 1


def test_human_notification_is_delivered_without_personal_data(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(events={"directory": str(tmp_path / "logs")}, deterrence={"enabled": False},
                  controller={"detecting_timeout_s": 20.0})
    w = World(clock, tmp_path, cfg=cfg)
    w.h.motion()
    w.h.frames(det(HUMAN, 0.9), n=3)
    w.h.frames(n=30)
    w.pump()
    (rec,) = w.backend.humans.values()
    assert set(rec) - {"status", "updates", "deviceId"} == {"externalEventId", "detectedAt", "confidence",
                                                            "duringDeterrence", "endedAt"}
    assert w.backend.threats == {}  # a human is never a threat


# ---- queue limits -------------------------------------------------------------------------------


def test_queue_is_bounded_updates_dropped_first(tmp_path) -> None:  # type: ignore[no-untyped-def]
    q = OutboxQueue(tmp_path / "q.sqlite3", max_ops=10, clock=lambda: 0.0)
    q.add([Op("threat", "create", f"a-{i}", {"i": i}) for i in range(6)])
    q.add([Op("threat", "update", f"a-{i}", {"u": i}) for i in range(6)])
    assert q.size() == 10 and q.counter("dropped_overflow") == 2
    ops = q.due(100)
    assert sum(o.op == "create" for o in ops) == 6  # creates survive


def test_dropped_create_takes_its_updates_and_future_ones(tmp_path) -> None:  # type: ignore[no-untyped-def]
    q = OutboxQueue(tmp_path / "q.sqlite3", max_ops=10, clock=lambda: 0.0)
    q.add([Op("threat", "create", f"a-{i}", {}) for i in range(12)])  # overflow drops a-0, a-1
    q.add([Op("threat", "update", "a-0", {"x": 1})])
    assert not q.has_create("threat", "a-0")
    assert all(o.external_id != "a-0" for o in q.due(100))
    assert q.counter("dropped_orphan_updates") == 1


def test_updates_are_merged_without_losing_deterrence(tmp_path) -> None:  # type: ignore[no-untyped-def]
    q = OutboxQueue(tmp_path / "q.sqlite3", clock=lambda: 0.0)
    q.add([Op("threat", "update", "a-1", {"deterrenceApplied": True, "deterrenceMethod": "light"})])
    q.add([Op("threat", "update", "a-1", {"lastSeenAt": "t2", "deterrenceApplied": False})])
    (item,) = q.due()
    assert item.payload == {"deterrenceApplied": True, "deterrenceMethod": "light", "lastSeenAt": "t2"}


def test_queue_survives_reopen(tmp_path) -> None:  # type: ignore[no-untyped-def]
    q = OutboxQueue(tmp_path / "q.sqlite3", clock=lambda: 0.0)
    q.add([Op("threat", "create", "a-1", {"x": 1})], position={"file": "events-20261219.jsonl", "offset": 42})
    q.close()
    q2 = OutboxQueue(tmp_path / "q.sqlite3", clock=lambda: 0.0)
    assert q2.size() == 1 and q2.position() == {"file": "events-20261219.jsonl", "offset": 42}


# ---- event log reading ----------------------------------------------------------------------------


def _line(**kw) -> str:  # type: ignore[no-untyped-def]
    return json.dumps(kw) + "\n"


def test_reader_follows_rotation_and_retention(tmp_path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / "events-20261218.jsonl").write_bytes((_line(type="a", seq=1)).encode())
    (tmp_path / "events-20261219.jsonl").write_bytes((_line(type="b", seq=2)).encode())
    (tmp_path / "events-20261219-1.jsonl").write_bytes((_line(type="c", seq=3)).encode())
    (tmp_path / "events-20261219-10.jsonl").write_bytes((_line(type="d", seq=4)).encode())
    r = EventLogReader(tmp_path)
    events, pos = r.read()
    assert [e["type"] for e in events] == ["a", "b", "c", "d"]  # numeric index order (-10 after -1)
    assert pos == {"file": "events-20261219-10.jsonl", "offset": len(_line(type="d", seq=4))}
    r2 = EventLogReader(tmp_path, position={"file": "events-20261217.jsonl", "offset": 9})  # deleted
    events2, _ = r2.read()
    assert [e["type"] for e in events2] == ["a", "b", "c", "d"] and r2.files_lost == 1


def test_reader_never_consumes_a_partial_line(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "events-20261219.jsonl"
    full = _line(type="a", seq=1)
    path.write_bytes((full + '{"type": "b", "se').encode())
    r = EventLogReader(tmp_path)
    events, pos = r.read()
    assert [e["type"] for e in events] == ["a"] and pos["offset"] == len(full)
    with path.open("a", encoding="utf-8") as fh:
        fh.write('q": 2}\n')
    events, _ = r.read()
    assert [e["type"] for e in events] == ["b"]


def test_reader_skips_corrupt_lines(tmp_path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / "events-20261219.jsonl").write_text("garbage\n" + _line(type="ok") + "[1,2]\n", encoding="utf-8")
    r = EventLogReader(tmp_path)
    events, _ = r.read()
    assert [e["type"] for e in events] == ["ok"] and r.bad_lines == 2


def test_reader_with_real_rotation_from_the_recorder(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path, max_file_mb=0.001)  # ~1 kB files -> many rotations
    for i in range(60):
        rec.record("probe", i=i, pad="x" * 40)
    rec.close()
    assert len(list(tmp_path.glob("events-*.jsonl"))) > 3
    events, _ = EventLogReader(tmp_path).read()
    assert [e["i"] for e in events] == list(range(60))


# ---- heartbeat / status freshness ------------------------------------------------------------------


def _status(tmp: Path, clock, **over) -> None:  # type: ignore[no-untyped-def]
    doc = {"schema": "beeguard.status/3", "boot_id": BOOT_ID, "mono": clock(), "wall": "2026-12-19T10:00:00.000Z",
           "clock_synced": True, "state": "IDLE", "live_actuators": False,
           "mode": {"simulated": True, "system_mode": "mock", "deterrence_enabled": True},
           "health": {"vision": {"ok": True, "summary": "ok"}, "relays": {"ok": True, "summary": "ok"}},
           "health_alerts": [], "servo": {"pan_deg": 1.5, "tilt_deg": -0.5, "position_source": "commanded"},
           "deterrence": {"light": False, "siren": False}, "permissions": {"servo_motion": True},
           "human": {"present": False, "tracking_allowed": True, "notify": True}, "fault": None}
    doc.update(over)
    (tmp / "status.json").write_text(json.dumps(doc), encoding="utf-8")


def test_heartbeat_reports_running_from_a_fresh_status(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    _status(tmp_path, clock)
    assert w.bridge.heartbeat(force=True)
    hb = w.backend.heartbeats[-1]
    assert hb["cameraStatus"] == "online" and hb["detectionStatus"] == "running"
    ss = hb["systemStatus"]
    assert ss["controllerRunning"] and ss["state"] == "IDLE" and ss["simulated"] is True
    assert ss["servo"] == {"panDeg": 1.5, "tiltDeg": -0.5, "positionSource": "commanded"}
    assert ss["humanSafetyActive"] is False and ss["updatedAt"]


@pytest.mark.parametrize("case, camera, detection, reason", [
    ("missing", "unknown", "error", "missing"),
    ("stale", "unknown", "error", "stale"),
    ("other boot", "unknown", "error", "other boot"),
    ("corrupt", "unknown", "error", "unreadable"),
])
def test_heartbeat_never_reports_a_stopped_controller_as_healthy(clock, tmp_path, case, camera, detection, reason) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    if case == "stale":
        _status(tmp_path, clock)
        clock.advance(w.cfg.bridge.status_stale_s + 1)
    elif case == "other boot":
        _status(tmp_path, clock, boot_id="another-boot")
    elif case == "corrupt":
        (tmp_path / "status.json").write_text("{half", encoding="utf-8")
    w.bridge.heartbeat(force=True)
    hb = w.backend.heartbeats[-1]
    assert (hb["cameraStatus"], hb["detectionStatus"]) == (camera, detection)
    assert hb["systemStatus"]["controllerRunning"] is False and hb["systemStatus"]["reason"] == reason


@pytest.mark.parametrize("over, camera, detection", [
    ({"state": "FAULT", "fault": "relay failure"}, "online", "error"),
    ({"state": "SHUTDOWN"}, "offline", "stopped"),
    ({"health": {"vision": {"ok": False, "summary": "camera probe failing"}}}, "error", "error"),
    ({"health": {}}, "unknown", "running"),
])
def test_heartbeat_maps_controller_state(clock, tmp_path, over, camera, detection) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    _status(tmp_path, clock, **over)
    w.bridge.heartbeat(force=True)
    hb = w.backend.heartbeats[-1]
    assert (hb["cameraStatus"], hb["detectionStatus"]) == (camera, detection)


def test_real_status_file_from_the_controller_feeds_the_heartbeat(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from core.status_file import StatusFileWriter

    w = World(clock, tmp_path)
    writer = StatusFileWriter(w.status_path)
    writer.submit(w.h.ctrl.status())
    writer.close()
    w.bridge.heartbeat(force=True)
    ss = w.backend.heartbeats[-1]["systemStatus"]
    assert ss["controllerRunning"] and ss["state"] == "IDLE"


def test_heartbeat_failure_does_not_stop_the_bridge(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    w = World(clock, tmp_path)
    w.backend.mode = "down"
    assert w.bridge.heartbeat(force=True) is False
    w.bridge.step()  # no exception
    assert w.bridge.stats.heartbeats_failed >= 1


# ---- secrets / isolation ------------------------------------------------------------------------


def test_device_key_never_reaches_logs_queue_or_errors(clock, tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
    caplog.set_level(logging.DEBUG)
    w = World(clock, tmp_path)
    w.backend.mode = "422"
    w.h.to_tracking()
    w.pump()
    w.backend.mode = "down"
    w.bridge.heartbeat(force=True)
    w.bridge.queue.close()
    assert DEVICE_KEY not in caplog.text
    assert DEVICE_KEY.encode() not in (tmp_path / "queue.sqlite3").read_bytes()
    assert DEVICE_KEY not in json.dumps(w.backend.heartbeats)


def test_safety_controller_never_imports_network_code() -> None:
    root = Path(__file__).resolve().parent.parent
    for path in [root / "main.py", *(root / "core").glob("*.py"), *(root / "hardware").glob("*.py"),
                 *(root / "vision").glob("*.py")]:
        text = path.read_text(encoding="utf-8")
        assert "import httpx" not in text and "from bridge" not in text and "import bridge" not in text, path
