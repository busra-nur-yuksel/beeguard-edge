"""Stage 5A: data contract for the cloud bridge (episodes, status file, clocks)."""

from __future__ import annotations

import json
import re
import threading
import time

import core.events as events_mod
from core.controller import Controller, State
from core.events import CachedClockSync, JsonlRecorder
from core.status_file import StatusFileWriter

from .helpers import BOAR, HUMAN, Harness, det, sim_cfg

EXTERNAL_ID = re.compile(r"^[A-Za-z0-9\-_:.]{1,64}$")  # backend DeviceThreatCreate.external_event_id


def ids(h: Harness, type_: str) -> list[str]:
    return [e.data.get("episode_id") for e in h.rec.of_type(type_)]


# ---- episodes ----------------------------------------------------------------------------------


def test_episode_id_is_stable_over_the_whole_threat(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.frames(n=10)  # boar gone -> target lost -> COOLDOWN
    assert h.ctrl.state is State.COOLDOWN
    (ended,) = h.rec.of_type("episode_ended")
    eid = ended.data["episode_id"]
    assert EXTERNAL_ID.match(eid) and eid.startswith("a-")
    for t in ("target_confirmed", "deterrence_started", "deterrence_stopped", "target_lost"):
        assert ids(h, t) == [eid], t
    assert ended.data["deterrence_applied"] is True
    assert ended.data["deterrence_method"] == "light_sound"
    assert ended.data["deterrence_result"] == "no_longer_visible"
    assert ended.data["label"] == BOAR and ended.data["last_seen_mono"] >= ended.data["started_mono"]


def test_deterrence_ending_while_target_is_visible_is_still_detected(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"species": {
        BOAR: {"allowed": True, "min_confidence": 0.6, "light_s": 1.0, "siren_s": 0.0, "priority": 2}}}))
    h.to_deterrence()
    h.frames(det(BOAR), n=10)  # still there when the 1 s session completes
    ended = h.rec.of_type("episode_ended")[-1].data
    assert ended["deterrence_method"] == "light"
    assert ended["deterrence_result"] == "still_detected"


def test_tracking_without_deterrence_is_not_applied(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    h.to_tracking()
    h.frames(det(BOAR), n=60)  # until max_tracking_s
    ended = h.rec.of_type("episode_ended")[-1].data
    assert ended["deterrence_applied"] is False and ended["deterrence_result"] == "not_applied"
    assert ended["deterrence_method"] is None


def test_human_safety_cut_is_not_claimed_as_success(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.frames(det(BOAR), det(HUMAN, 0.8))
    ended = h.rec.of_type("episode_ended")[-1].data
    assert ended["deterrence_applied"] is True and ended["deterrence_result"] == "unknown"


def test_pir_alone_never_creates_an_episode(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(n=40)  # PIR woke the camera, nothing confirmed
    assert h.ctrl.state is State.IDLE
    assert not h.rec.of_type("episode_ended") and not h.rec.of_type("target_confirmed")


def test_human_alone_never_creates_an_animal_episode(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(HUMAN, 0.9), n=40)
    assert not h.rec.of_type("episode_ended")
    (detected,) = h.rec.of_type("human_detected")
    assert detected.data["human_episode_id"].startswith("h-")


def test_reconfirmation_in_the_same_wake_keeps_the_episode(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}, search={"enabled": False},
                               controller={"detecting_timeout_s": 20.0}))
    h.to_tracking()
    first = h.ctrl.episode
    assert first is not None
    h.frames(n=10)  # lost while tracking -> DETECTING
    assert h.ctrl.state is State.DETECTING and h.ctrl.episode is first
    h.frames(det(BOAR), n=4)
    assert h.ctrl.state is State.TRACKING
    assert ids(h, "target_confirmed") == [first.episode_id, first.episode_id]


def test_shutdown_ends_the_episode(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.ctrl.shutdown("test")
    ended = h.rec.of_type("episode_ended")[-1].data
    assert ended["reason"] == "shutdown" and ended["deterrence_result"] == "unknown"


def test_episode_ids_are_unique_across_controller_runs(clock) -> None:  # type: ignore[no-untyped-def]
    a, b = Harness(clock), Harness(clock)
    assert a.ctrl.run_id != b.ctrl.run_id


# ---- status (schema /3) -------------------------------------------------------------------------


def test_status_v3_contains_monitoring_fields_without_personal_data(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR), det(HUMAN, 0.8), n=4)
    st = h.ctrl.status()
    assert st["schema"] == "beeguard.status/3"
    assert st["mode"]["simulated"] is True and st["mode"]["system_mode"] == "mock"
    assert set(st["human"]) == {"present", "tracking_allowed", "notify"} and st["human"]["present"]
    assert st["servo"]["position_source"] == "commanded"
    assert st["episode"] is not None and st["episode"]["label"] == BOAR
    assert set(st["permissions"]) == {"servo_motion", "human_tracking", "light", "siren"}
    assert "loop" in st and "health_alerts" in st
    text = json.dumps(st)
    assert "person" not in text  # no human label, box or count anywhere


def test_status_does_not_touch_the_file_system(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)

    def boom() -> None:
        raise AssertionError("status() must not probe the clock-sync file")

    monkeypatch.setattr(events_mod, "clock_synchronized", boom)
    st = h.ctrl.status()
    assert st["clock_synced"] is None  # added later by the writer threads


# ---- status file ---------------------------------------------------------------------------------


def test_status_file_is_written_in_idle_and_fault(clock, tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "status.json"
    writer = StatusFileWriter(path, CachedClockSync(probe=lambda: True))
    h = Harness(clock, start=False)
    h.ctrl = Controller(h.cfg, h.hw, h.vision, h.rec, clock=clock, status_writer=writer)
    h.ctrl.start()
    h.tick(0.1)
    _wait_for(lambda: path.exists())
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["state"] == "IDLE" and doc["clock_synced"] is True and doc["schema"] == "beeguard.status/3"
    h.ctrl._critical("test fault")  # noqa: SLF001
    h.tick(6.0)
    _wait_for(lambda: json.loads(path.read_text(encoding="utf-8"))["state"] == "FAULT")
    assert json.loads(path.read_text(encoding="utf-8"))["fault"] == "test fault"
    h.ctrl.shutdown("test")
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "SHUTDOWN"
    assert not (tmp_path / "status.json.tmp").exists()


def test_status_writer_submit_never_blocks(tmp_path) -> None:  # type: ignore[no-untyped-def]
    gate = threading.Event()
    writer = StatusFileWriter(tmp_path / "s.json", CachedClockSync(probe=lambda: gate.wait(5) and None))
    writer.submit({"n": 0})  # the writer thread is now stuck in the slow probe
    t0 = time.perf_counter()
    for i in range(1, 200):
        writer.submit({"n": i})
    assert time.perf_counter() - t0 < 0.05
    gate.set()
    writer.close()
    assert json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))["n"] == 199  # newest wins
    assert writer.replaced >= 197


def test_event_lines_carry_the_clock_sync_flag(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path)
    monkeypatch.setattr(rec, "_clock_synced", CachedClockSync(probe=lambda: False))
    rec.record("probe", x=1)
    rec.close()
    (line,) = next(tmp_path.glob("events-*.jsonl")).read_text(encoding="utf-8").splitlines()
    doc = json.loads(line)
    assert doc["clock_synced"] is False and doc["type"] == "probe" and doc["seq"] == 1


def test_cached_clock_sync_respects_ttl() -> None:
    calls = []
    now = [0.0]
    sync = CachedClockSync(ttl_s=10.0, probe=lambda: calls.append(1) or True, clock=lambda: now[0])
    for _ in range(5):
        sync()
    now[0] = 11.0
    sync()
    assert len(calls) == 2


def _wait_for(cond, timeout_s: float = 3.0) -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        try:
            if cond():
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.01)
    raise AssertionError("condition not reached")
