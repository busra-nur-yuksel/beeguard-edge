"""Closed-loop scenarios: controller + mock pan-tilt + simulated world.

Deterministic (fake clock). Covers: convergence before deterrence, moving
targets, mechanical limits, multiple animals, target loss and bounded
re-search, safety violations, jitter, miscalibration and telemetry.
"""

from __future__ import annotations

from core.controller import State
from core.telemetry import SCHEMA

from .helpers import BADGER, BOAR, HUMAN, Harness, sim_cfg
from .sim_world import Body, WorldSim


def events_between(h: Harness, first: str, second: str) -> bool:
    types = h.rec.types()
    return first in types and second in types and types.index(first) < types.index(second)


def start(clock, body: Body, cfg=None, **sim_kw):  # type: ignore[no-untyped-def]
    h = Harness(clock, cfg or sim_cfg())
    sim = WorldSim(h, **sim_kw)
    sim.add(body)
    h.motion()
    return h, sim


def pan_tilt_limits_respected(h: Harness) -> bool:
    driver = h.hw.pan_tilt._driver  # type: ignore[attr-defined]  # noqa: SLF001
    return all(a is None or 75.0 <= a <= 105.0 for _, a in driver.history)


# ---- convergence / aim before deterrence -------------------------------------------------


def test_converges_on_offset_target_before_deterring(clock) -> None:  # type: ignore[no-untyped-def]
    boar = Body(BOAR, az=12.0, el=-8.0)
    h, sim = start(clock, boar)
    while not h.relay_low_ever() and clock.now < 1010:
        sim.step()
        if not h.relay_low_ever():
            pre_error = sim.angular_error(boar)
    assert h.ctrl.state is State.DETERRENCE
    assert pre_error < h.cfg.aiming.on_target_deg  # already centered when it switched on
    assert events_between(h, "target_aimed", "deterrence_started")
    aim = h.rec.of_type("deterrence_started")[0].data["status"]["aim"]
    assert aim["aimed"] and max(map(abs, aim["error_deg"])) < h.cfg.aiming.on_target_deg
    assert h.hw.pan_tilt.pan.current_logical > 10.0 and h.hw.pan_tilt.tilt.current_logical < -6.0
    assert pan_tilt_limits_respected(h)


def test_tracking_continues_during_deterrence_for_moving_target(clock) -> None:  # type: ignore[no-untyped-def]
    boar = Body(BOAR, az=0.0, el=0.0)
    h, sim = start(clock, boar)
    sim.run(1.0)
    assert h.ctrl.state is State.DETERRENCE
    boar.v_az = 2.0  # slow walk to the right
    errors = []
    for _ in range(15):
        sim.step()
        errors.append(sim.angular_error(boar))
    assert h.ctrl.state is State.DETERRENCE
    assert max(errors) < h.cfg.aiming.on_target_deg  # platform follows
    # By design the platform may trail the target by up to resume_deg (hysteresis);
    # the earlier fixed bound (> 2.0 deg) was stricter than the design.
    assert boar.az - h.hw.pan_tilt.pan.current_logical <= h.cfg.aiming.resume_deg + 0.1


def test_target_beyond_mechanical_range_is_never_deterred(clock) -> None:  # type: ignore[no-untyped-def]
    h, sim = start(clock, Body(BOAR, az=25.0, el=0.0))  # pan range is only +/-15 deg
    sim.run(5.0)
    assert h.ctrl.state is State.TRACKING
    assert not h.relay_low_ever()
    assert h.rec.of_type("target_out_of_reach")
    assert "mechanical" in h.rec.of_type("deterrence_denied")[-1].data["reason"]
    assert abs(h.hw.pan_tilt.pan.current_logical - 15.0) < 1e-6
    assert pan_tilt_limits_respected(h)


def test_target_running_off_during_deterrence_stops_it(clock) -> None:  # type: ignore[no-untyped-def]
    boar = Body(BOAR, az=0.0, el=0.0)
    h, sim = start(clock, boar)
    sim.run(1.0)
    assert h.ctrl.state is State.DETERRENCE
    boar.v_az = 40.0  # far faster than the 30 deg/s servo
    sim.run(2.0)
    assert h.outputs_off()
    reason = h.rec.of_type("deterrence_stopped")[-1].data["reason"]
    assert reason in ("lost aim on target", "target lost")


# ---- multiple animals -----------------------------------------------------------------------------


def test_two_similar_animals_no_ping_pong(clock) -> None:  # type: ignore[no-untyped-def]
    h, sim = start(clock, Body(BOAR, az=-6.0, el=0.0, confidence=0.9),
                   cfg=sim_cfg(deterrence={"enabled": False}))
    sim.add(Body(BOAR, az=6.0, el=0.0, confidence=0.9))
    sim.run(5.0)
    assert h.ctrl.state is State.TRACKING
    assert not h.rec.of_type("target_switched")
    assert h.ctrl.tracker.switches <= 1


def test_higher_priority_animal_taken_over_in_tracking(clock) -> None:  # type: ignore[no-untyped-def]
    h, sim = start(clock, Body(BADGER, az=-5.0, el=0.0), cfg=sim_cfg(deterrence={"enabled": False}))
    sim.run(1.5)
    assert h.ctrl.target.label == BADGER
    sim.add(Body(BOAR, az=8.0, el=0.0))  # higher priority appears
    sim.run(3.0)
    assert h.ctrl.target.label == BOAR
    assert len(h.rec.of_type("target_switched")) == 1


def test_no_target_switch_during_deterrence(clock) -> None:  # type: ignore[no-untyped-def]
    h, sim = start(clock, Body(BADGER, az=0.0, el=0.0))
    sim.run(1.0)
    assert h.ctrl.state is State.DETERRENCE and h.ctrl.target.label == BADGER
    sim.add(Body(BOAR, az=10.0, el=0.0))
    sim.run(1.5)
    assert h.ctrl.target.label == BADGER  # locked while outputs are on
    assert not h.rec.of_type("target_switched")


# ---- loss and search --------------------------------------------------------------------------------


def test_loss_in_tracking_starts_bounded_search(clock) -> None:  # type: ignore[no-untyped-def]
    boar = Body(BOAR, az=5.0, el=0.0, v_az=2.0)
    h, sim = start(clock, boar, cfg=sim_cfg(deterrence={"enabled": False},
                                             controller={"detecting_timeout_s": 10.0}))
    sim.run(2.0)
    origin_pan = h.hw.pan_tilt.pan.current_logical
    boar.visible = False  # hides behind a bush
    sim.run(13.0)
    assert h.rec.of_type("search_started") and h.rec.of_type("search_finished")
    assert not h.relay_low_ever()
    pans = [a for ch, a in h.hw.pan_tilt._driver.history if ch == 0 and a is not None]  # type: ignore[attr-defined]  # noqa: SLF001
    assert max(p - 90.0 for p in pans) <= origin_pan + h.cfg.search.max_offset_deg + 3.0
    assert h.ctrl.state is State.IDLE


def test_search_reacquires_reappearing_target(clock) -> None:  # type: ignore[no-untyped-def]
    boar = Body(BOAR, az=3.0, el=0.0)
    h, sim = start(clock, boar, cfg=sim_cfg(deterrence={"enabled": False}))
    sim.run(1.5)
    boar.visible = False
    sim.run(2.0)
    assert h.ctrl.state is State.DETECTING
    boar.visible = True
    sim.run(2.0)
    assert h.ctrl.state is State.TRACKING


def test_loss_during_deterrence_goes_to_cooldown_and_homes(clock) -> None:  # type: ignore[no-untyped-def]
    boar = Body(BOAR, az=8.0, el=0.0)
    h, sim = start(clock, boar)
    sim.run(3.0)
    assert h.ctrl.state is State.DETERRENCE
    boar.visible = False
    sim.run(2.0)
    assert h.outputs_off() and h.ctrl.state is State.COOLDOWN
    assert not h.rec.of_type("search_started")  # no chasing after a deterrence
    sim.run(2.0)
    assert abs(h.hw.pan_tilt.pan.current_logical) < 1e-6  # back to center


# ---- safety violations ----------------------------------------------------------------------------


def test_human_stops_deterrence_while_safety_is_unverified(clock) -> None:  # type: ignore[no-untyped-def]
    # Updated 19 Dec 2026 (user decision): a human no longer blocks the frame;
    # each output is switched off unless verified safe with a human (default: none).
    boar = Body(BOAR, az=0.0, el=0.0, v_az=3.0)
    h, sim = start(clock, boar)
    sim.run(1.0)
    assert h.ctrl.state is State.DETERRENCE
    sim.add(Body(HUMAN, az=-5.0, el=0.0, confidence=0.5))
    sim.step()
    assert h.outputs_off() and h.ctrl.state is State.COOLDOWN
    assert h.rec.of_type("deterrence_stopped")[-1].data["reason"].startswith("human present:")
    assert {e.data["output"] for e in h.rec.of_type("deterrence_output_stopped")} == {"light", "siren"}


def test_animal_has_priority_over_a_visible_human(clock) -> None:  # type: ignore[no-untyped-def]
    # Updated 19 Dec 2026 (user decision): the animal is tracked even with a human in
    # view (previously the platform froze). Outputs stay off: not verified safe.
    h, sim = start(clock, Body(BOAR, az=10.0, el=0.0))
    sim.add(Body(HUMAN, az=-10.0, el=0.0, confidence=0.6))
    sim.run(3.0)
    assert h.hw.pan_tilt.pan.current_logical > 5.0  # towards the boar, never towards the human
    assert not h.relay_low_ever()
    assert any(e.data["reason"].startswith("human present:") for e in h.rec.of_type("deterrence_denied"))


def test_missing_human_check_blocks_and_stops(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(vision={"human_model": {"enabled": True, "path": "models/yolo11n.pt"}})
    boar = Body(BOAR, az=0.0, el=0.0)
    h, sim = start(clock, boar, cfg=cfg)
    sim.run(1.0, human_checked=False)
    assert not h.relay_low_ever()
    sim.run(1.0, human_checked=True)
    assert h.ctrl.state is State.DETERRENCE
    sim.step(human_checked=False)
    assert h.outputs_off()


# ---- jitter / calibration --------------------------------------------------------------------------


def test_detection_jitter_does_not_cause_servo_chatter(clock) -> None:  # type: ignore[no-untyped-def]
    h, sim = start(clock, Body(BOAR, az=4.0, el=0.0), cfg=sim_cfg(deterrence={"enabled": False}),
                   jitter=0.01, seed=3)
    sim.run(3.0)  # converge
    driver = h.hw.pan_tilt._driver  # type: ignore[attr-defined]  # noqa: SLF001
    before = len(driver.history)
    sim.run(5.0)  # 50 noisy frames on a still target
    assert len(driver.history) - before <= 4  # deadband + hysteresis + smoothing


def test_wrong_axis_sign_never_leads_to_deterrence(clock) -> None:  # type: ignore[no-untyped-def]
    # Real platform turns the opposite way to what the config assumes.
    h, sim = start(clock, Body(BOAR, az=8.0, el=0.0), pan_sign=-1)
    sim.run(6.0)
    assert not h.relay_low_ever()
    assert h.ctrl.state is not State.DETERRENCE


def test_fov_mismatch_still_converges(clock) -> None:  # type: ignore[no-untyped-def]
    # Configured FOV 20 % off: gain error only slows convergence (gain <= 1).
    boar = Body(BOAR, az=10.0, el=5.0)
    h, sim = start(clock, boar, hfov_deg=52.0, vfov_deg=40.0)
    while not h.relay_low_ever() and clock.now < 1010:
        sim.step()
    assert h.rec.of_type("deterrence_started")
    assert sim.angular_error(boar) < h.cfg.aiming.on_target_deg


# ---- telemetry --------------------------------------------------------------------------------------


def test_status_events_carry_app_ready_schema(clock) -> None:  # type: ignore[no-untyped-def]
    h, sim = start(clock, Body(BOAR, az=6.0, el=-3.0))
    sim.run(4.0)
    statuses = h.rec.of_type("status")
    assert len(statuses) >= 3  # ~1 per second while active
    last = statuses[-1].data
    assert last["schema"] == SCHEMA and last["state"] == "DETERRENCE"
    assert last["target"]["label"] == BOAR and 0 <= last["target"]["confidence"] <= 1
    assert set(last["servo"]) >= {"pan_deg", "tilt_deg", "pan_target_deg", "tilt_target_deg"}
    assert last["aim"]["aimed"] is True
    assert last["deterrence"]["light"] is True and last["live_actuators"] is False
    started = h.rec.of_type("deterrence_started")[0].data
    assert started["status"]["target"]["label"] == BOAR


def test_no_status_events_in_idle(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.tick(0.5, n=10)
    assert not h.rec.of_type("status")
    assert h.ctrl.status()["state"] == "IDLE" and h.ctrl.status()["target"] is None
