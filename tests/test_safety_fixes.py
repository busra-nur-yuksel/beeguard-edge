"""Tests for the audit fixes: Y1 human lock, Y4 motion permission, Y5 per-output
permissions, Y6 periodic health, O3 PIR wake handling, O5, D1, D2."""

from __future__ import annotations

import logging

import pytest

from config import ConfigError, parse_config
from core.controller import Controller, State
from core.deterrence import DeterrenceSession
from core.events import MemoryRecorder
from hardware.factory import build_hardware
from hardware.interfaces import HealthStatus

from .helpers import BOAR, HUMAN, FakeVision, Harness, det, sim_cfg, sim_raw
from .sim_world import Body, WorldSim
from .test_factory import _patch_real


def servo_writes(h: Harness) -> int:
    return len(h.hw.pan_tilt._driver.history)  # type: ignore[attr-defined]  # noqa: SLF001


# ---- Y1: no automatic motion while/after a human is visible ---------------------------------


def test_human_stopping_deterrence_does_not_move_platform(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    sim = WorldSim(h)
    sim.add(Body(BOAR, az=10.0, el=0.0))
    h.motion()
    while h.ctrl.state is not State.DETERRENCE and clock.now < 1020:
        sim.step()
    sim.add(Body(HUMAN, az=5.0, el=0.0, confidence=0.6))
    sim.step()
    assert h.ctrl.state is State.COOLDOWN and h.ctrl.human_present
    pan = h.hw.pan_tilt.pan.current_logical
    writes = servo_writes(h)
    h.tick(0.5, n=40)  # whole cooldown and beyond: no vision, human status unknown
    assert h.ctrl.state is State.IDLE
    assert h.hw.pan_tilt.pan.current_logical == pan  # no homing behind a human's back
    assert servo_writes(h) == writes
    assert h.rec.of_type("human_safety_engaged")


def test_human_mode_released_only_by_clear_frames_after_hold(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}, pir={"min_event_interval_s": 0.5},
                               controller={"detecting_timeout_s": 20.0}))
    h.motion()
    h.frames(det(HUMAN, 0.6), n=2)
    assert h.ctrl.human_present
    h.frames(n=3, dt=0.2)  # clear frames, but the hold time (5 s) has not passed
    assert h.ctrl.human_present
    h.frames(n=25, dt=0.2)  # 5 s of human-free frames
    assert not h.ctrl.human_present
    assert h.rec.of_type("human_safety_released")


def test_deferred_homing_after_human_mode_release(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(controller={"cooldown_s": 1.0}, pir={"min_event_interval_s": 0.5}))
    sim = WorldSim(h)
    boar = sim.add(Body(BOAR, az=10.0, el=0.0))
    h.motion()
    while h.ctrl.state is not State.DETERRENCE and clock.now < 1020:
        sim.step()
    human = sim.add(Body(HUMAN, az=5.0, el=0.0, confidence=0.6))
    sim.step()
    h.tick(0.5, n=6)  # cooldown -> IDLE, platform frozen
    pan = h.hw.pan_tilt.pan.current_logical
    assert pan > 5.0
    human.visible = boar.visible = False
    h.motion()  # next wake: human-free frames
    sim.run(7.0)
    assert not h.ctrl.human_present
    h.tick(0.1, n=20)  # back in IDLE: the deferred homing may run now
    assert abs(h.hw.pan_tilt.pan.current_logical) < 1e-6


def test_unchecked_frames_never_release_human_mode(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(deterrence={"enabled": False},
                  vision={"human_model": {"enabled": True, "path": "models/yolo11n.pt"}})
    h = Harness(clock, cfg)
    h.motion()
    h.vision.push(det(HUMAN, 0.6), human_checked=True)
    h.tick(0.2)
    for _ in range(40):  # 8 s of frames the human detector did NOT check
        h.vision.push(human_checked=False)
        h.tick(0.2)
    assert h.ctrl.human_present


def test_human_below_threshold_does_not_engage_human_mode(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR), det(HUMAN, 0.1), n=3)
    assert not h.ctrl.human_present


# ---- Y4: separate permission for real servo motion ------------------------------------------


def live_harness(clock, monkeypatch, **sections):  # type: ignore[no-untyped-def]
    _patch_real(monkeypatch)
    cfg = sim_cfg(system={"mode": "real", "dry_run": False}, **sections)
    hw = build_hardware(cfg, clock=clock)
    vision = FakeVision(clock)
    rec = MemoryRecorder(clock)
    ctrl = Controller(cfg, hw, vision, rec, clock=clock)
    ctrl.start()
    h = Harness.__new__(Harness)
    h.clock, h.cfg, h.hw, h.vision, h.rec, h.ctrl = clock, cfg, hw, vision, rec, ctrl
    return h


def test_real_servos_never_move_without_permission(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = live_harness(clock, monkeypatch)
    assert not h.hw.motion_permitted
    assert h.ctrl.state is State.IDLE  # not homed on purpose is healthy
    assert h.rec.of_type("servo_motion_not_permitted")
    sim = WorldSim(h)
    sim.add(Body(BOAR, az=8.0, el=0.0))
    h.motion()
    sim.run(4.0)
    assert servo_writes(h) == 0  # not even homing
    assert not h.relay_low_ever()
    assert h.ctrl.status()["servo"]["motion_permitted"] is False


def test_real_servos_move_with_permission(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = live_harness(clock, monkeypatch, permissions={"servo_motion": True})
    assert h.hw.motion_permitted and servo_writes(h) == 2  # homed both axes
    sim = WorldSim(h)
    sim.add(Body(BOAR, az=8.0, el=0.0))
    h.motion()
    sim.run(3.0)
    assert h.hw.pan_tilt.pan.current_logical > 5.0
    assert not h.relay_low_ever()  # deterrence still needs its own permissions + validations


def test_self_check_does_not_home_real_servos_without_permission(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import main

    _patch_real(monkeypatch)
    cfg = sim_cfg(system={"mode": "real", "dry_run": False})
    built = []
    original = main.build_hardware

    def capture(c):  # type: ignore[no-untyped-def]
        hw = original(c)
        built.append(hw)
        return hw

    monkeypatch.setattr(main, "build_hardware", capture)
    assert main.run_self_check(cfg, home=True) == 0
    assert built[0].pan_tilt._driver.history == []  # noqa: SLF001


# ---- Y5: separate output permissions; automatic siren gated ------------------------------------


def _validated_live_raw(**perms):  # type: ignore[no-untyped-def]
    raw = sim_raw(system={"mode": "real", "dry_run": False}, vision={"human_detection_validated": True},
                  aiming={"calibrated": True})
    for ch in raw["relay"]["channels"].values():
        ch["validated"] = True
    raw["servo"]["pan"]["validated"] = raw["servo"]["tilt"]["validated"] = True
    for sp in raw["deterrence"]["species"].values():
        sp["validated"] = True
    raw["permissions"] = perms
    return raw


@pytest.mark.parametrize(
    "perms, light, siren",
    [
        ({}, False, False),
        ({"light": True}, True, False),
        ({"light": True, "siren": True}, True, False),  # surrounding not validated
        ({"siren": True, "siren_environment_validated": True}, False, True),
        ({"light": True, "siren": True, "siren_environment_validated": True}, True, True),
    ],
)
def test_output_permissions(clock, perms, light, siren) -> None:  # type: ignore[no-untyped-def]
    from core.policy import Candidate, DeterrencePolicy

    cfg = parse_config(_validated_live_raw(**perms))
    policy = DeterrencePolicy(cfg, aiming_calibrated=True, clock=clock)
    assert policy.outputs_permitted() == {"light": light, "siren": siren}
    d = policy.decide(Candidate(BOAR, 0.9, (0, 0, 1, 1), cfg.deterrence.species[BOAR]))
    assert d.allowed == (light or siren)
    if d.allowed:
        assert (d.light_s > 0) == light and (d.siren_s > 0) == siren


def test_siren_needs_validated_human_detection(clock) -> None:  # type: ignore[no-untyped-def]
    from core.policy import DeterrencePolicy

    raw = _validated_live_raw(siren=True, siren_environment_validated=True)
    raw["vision"]["human_detection_validated"] = False
    cfg = parse_config(raw)
    assert DeterrencePolicy(cfg, aiming_calibrated=True, clock=clock).outputs_permitted()["siren"] is False


def test_mock_outputs_are_always_simulated(clock) -> None:  # type: ignore[no-untyped-def]
    from core.policy import DeterrencePolicy

    assert DeterrencePolicy(sim_cfg(), clock=clock).outputs_permitted() == {"light": True, "siren": True}


# ---- Y6: periodic health ------------------------------------------------------------------------


def test_dead_relay_watchdog_is_detected_periodically(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.hw.relays.stop_watchdog()
    h.tick(5.1)
    assert h.ctrl.state is State.FAULT
    assert "relays" in (h.ctrl.fault_reason or "")
    assert h.rec.of_type("health_alert")[0].data["component"] == "relays"


def test_stalled_vision_is_critical(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.vision.healthy = False
    h.tick(1.1)
    assert h.ctrl.state is State.FAULT


def test_stuck_pir_is_an_alert_not_a_fault(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.pir_pin.set_level(True)
    for _ in range(30):
        h.tick(5.0)
    assert h.ctrl.state is not State.FAULT
    alerts = [e for e in h.rec.of_type("health_alert") if e.data["component"] == "pir"]
    assert len(alerts) == 1  # edge-triggered, not every 5 s
    h.pir_pin.set_level(False)
    h.tick(5.1, n=3)  # debounce needs one poll, the health check runs before the poll
    assert any(e.data["component"] == "pir" for e in h.rec.of_type("health_recovered"))


def test_health_is_in_status(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.tick(5.1)
    health = h.ctrl.status()["health"]
    assert set(health) == {"relays", "pir", "pan_tilt", "vision"} and all(v["ok"] for v in health.values())


# ---- O3: PIR wake handling -------------------------------------------------------------------------


def test_repeated_motion_cannot_keep_detecting_forever(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(pir={"min_event_interval_s": 0.5},
                               controller={"max_detecting_s": 12.0, "detecting_timeout_s": 5.0}))
    start = clock.now
    h.motion()
    for _ in range(12):
        for _ in range(5):
            h.frames()
        h.motion()
    timeouts = [e for e in h.rec.of_type("state") if e.data.get("reason") == "detecting timeout"]
    assert timeouts, "motion kept the system awake forever"
    assert timeouts[0].mono - start <= 12.0 + 0.5  # capped by max_detecting_s


def test_pir_still_high_after_cooldown_triggers_one_recheck(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(controller={"cooldown_s": 1.0}))
    h.to_deterrence()
    h.pir_pin.set_level(True)  # animal stays; HC-SR505 keeps its output HIGH
    h.frames(det(BOAR), n=25)  # deterrence completes -> COOLDOWN
    h.tick(0.5, n=4)
    assert h.rec.of_type("pir_recheck")
    assert h.ctrl.state is State.DETECTING
    h.tick(0.5, n=30)  # no camera results -> back to IDLE; no endless re-checks
    assert len(h.rec.of_type("pir_recheck")) == 1


# ---- O5 / D1 / D2 -----------------------------------------------------------------------------------


def test_heartbeat_cannot_be_disabled_on_real_actuators() -> None:
    with pytest.raises(ConfigError, match="heartbeat_timeout_s must be > 0"):
        parse_config(sim_raw(system={"mode": "real", "dry_run": False}, relay={"heartbeat_timeout_s": 0.0}))
    assert parse_config(sim_raw(relay={"heartbeat_timeout_s": 0.0})).relay.heartbeat_timeout_s == 0.0


def test_clamp_warning_is_rate_limited(clock, caplog) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    with caplog.at_level(logging.WARNING, logger="hardware.servo"):
        for _ in range(50):
            h.hw.pan_tilt.pan.set_target(40.0)
            clock.advance(0.1)
    clamps = [r for r in caplog.records if "clamped" in r.getMessage()]
    assert h.hw.pan_tilt.pan.clamp_events == 50 and 1 <= len(clamps) <= 2


def test_session_outcome_distinguishes_relay_cut(clock) -> None:  # type: ignore[no-untyped-def]
    hw = build_hardware(sim_cfg(), clock=clock)
    hw.relays.open()
    session = DeterrenceSession({"light": hw.projector, "siren": hw.siren}, max_session_s=15.0, clock=clock)
    session.start(BOAR, {"light": 4.0})
    clock.advance(1.0)
    hw.relays.turn_off("light", "heartbeat lost")
    assert session.finished()
    assert session.outcome().startswith("outputs switched off early")
    session2 = DeterrenceSession({"light": hw.projector}, max_session_s=15.0, clock=clock)
    clock.advance(3.0)
    session2.start(BOAR, {"light": 2.0})
    clock.advance(2.0)
    assert session2.outcome() == "completed"


def test_health_ok_status_object() -> None:
    assert HealthStatus(True, "ok").ok


# ---- loop timing monitor (loop gap investigation, 19 Dec 2026) ----------------


def test_loop_stall_is_recorded_and_rate_limited(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    ctrl = h.ctrl
    t = clock()
    for gap in (0.05, 0.05, 0.6, 0.05, 0.7):  # two stalls 0.75 s apart -> one event
        t += gap
        ctrl._note_loop_gap(t)  # noqa: SLF001
    assert ctrl.loop_stalls == 2
    assert abs(ctrl.max_loop_gap_s - 0.7) < 1e-9
    events = h.rec.of_type("loop_stall")
    assert len(events) == 1 and events[0].data["gap_s"] == 0.6
    t += 61.0  # after the log interval the next stall is logged again
    ctrl._note_loop_gap(t)  # noqa: SLF001
    assert len(h.rec.of_type("loop_stall")) == 2


def test_loop_stall_threshold_must_exceed_period() -> None:
    with pytest.raises(ConfigError, match="loop_stall_warn_s"):
        sim_cfg(controller={"loop_period_s": 0.05, "loop_stall_warn_s": 0.05})
