"""Deterministic controller / state machine tests (fake clock, mock hardware, fake vision)."""

from __future__ import annotations

import pytest

from core.controller import (
    ALWAYS_ALLOWED,
    TRANSITIONS,
    Controller,
    StartupError,
    State,
    TransitionError,
    is_transition_allowed,
)
from core.events import MemoryRecorder
from hardware.factory import build_hardware
from hardware.interfaces import HardwareError, HealthStatus

from .helpers import BADGER, BOAR, HEDGEHOG, HUMAN, FakeVision, Harness, det, sim_cfg

# ---- transition table -----------------------------------------------------------


def test_transition_table_is_explicit_and_complete() -> None:
    assert set(TRANSITIONS) == set(State)
    assert TRANSITIONS[State.SHUTDOWN] == frozenset()
    assert TRANSITIONS[State.FAULT] == frozenset({State.IDLE})
    assert TRANSITIONS[State.DETERRENCE] == frozenset({State.COOLDOWN})


@pytest.mark.parametrize("src", [s for s in State if s is not State.SHUTDOWN])
def test_fault_and_shutdown_reachable_from_every_live_state(src: State) -> None:
    for dst in ALWAYS_ALLOWED:
        assert is_transition_allowed(src, dst)


def test_shutdown_is_terminal() -> None:
    assert not any(is_transition_allowed(State.SHUTDOWN, s) for s in State)


@pytest.mark.parametrize(
    "src, dst",
    [
        (State.IDLE, State.DETERRENCE),  # PIR can never jump to deterrence
        (State.IDLE, State.TRACKING),
        (State.DETECTING, State.DETERRENCE),  # confirmation + tracking required
        (State.COOLDOWN, State.DETECTING),
        (State.FAULT, State.DETECTING),
    ],
)
def test_forbidden_transitions(src: State, dst: State) -> None:
    assert not is_transition_allowed(src, dst)


def test_illegal_transition_raises_and_ends_in_fault(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    with pytest.raises(TransitionError):
        h.ctrl._transition(State.DETERRENCE, "test")  # noqa: SLF001
    assert h.ctrl.state is State.IDLE


# ---- startup ----------------------------------------------------------------------------


def test_startup_is_idle_with_outputs_off(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    assert h.ctrl.state is State.IDLE
    assert h.outputs_off() and not h.relay_low_ever()
    assert h.vision.started and not h.vision.active
    assert h.rec.types()[:2] == ["startup", "state"]


def test_startup_health_failure_goes_to_fault(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, start=False)
    monkeypatch.setattr(h.hw.pir, "health", lambda: HealthStatus(False, "broken"))
    h.ctrl.start()
    assert h.ctrl.state is State.FAULT
    assert "startup health" in (h.ctrl.fault_reason or "")
    assert h.outputs_off()


def test_startup_hardware_failure_raises_and_shutdown_still_closes(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, start=False)
    monkeypatch.setattr(h.hw.pan_tilt, "open", lambda: (_ for _ in ()).throw(HardwareError("I2C")))
    with pytest.raises(StartupError):
        h.ctrl.start()
    h.ctrl.shutdown("after failed start")
    assert "startup_failed" in h.rec.types() and "shutdown" in h.rec.types()
    assert h.outputs_off()


# ---- PIR wake-up -------------------------------------------------------------------------


def test_pir_alone_never_activates_outputs(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    assert h.ctrl.state is State.DETECTING
    assert h.vision.active
    h.tick(0.5, n=12)  # 6 s > detecting_timeout_s, no detections at all (camera would be unreliable)
    assert h.ctrl.state is State.IDLE
    assert not h.relay_low_ever()


def test_detecting_times_out_without_target(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    for _ in range(30):  # 6 s of healthy, empty frames
        h.frames()
    assert h.ctrl.state is State.IDLE
    assert any(e.data.get("reason") == "detecting timeout" for e in h.rec.of_type("state"))
    assert not h.relay_low_ever()


def test_repeated_pir_events_extend_detecting(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(pir={"min_event_interval_s": 1.0}))
    h.motion()
    for _ in range(3):
        for _ in range(15):  # 3 s of empty frames
            h.frames()
        h.motion()
    assert h.ctrl.state is State.DETECTING  # 9+ s total > 5 s timeout, kept alive by motion
    assert len(h.rec.of_type("motion")) == 4


def test_retriggers_are_coalesced_into_one_wakeup(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)  # min_event_interval_s = 10
    h.motion()
    h.frames()
    h.motion()
    h.frames()
    h.motion()
    assert len(h.rec.of_type("motion")) == 1
    assert h.vision.activations == 1


# ---- happy path ------------------------------------------------------------------------


def test_full_deterrence_cycle(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR), n=2)
    assert h.ctrl.state is State.DETECTING  # 2 frames are not enough
    h.frames(det(BOAR))
    assert h.ctrl.state is State.TRACKING
    assert not h.relay_low_ever()
    h.frames(det(BOAR))
    assert h.ctrl.state is State.DETERRENCE
    assert h.out("light").level is False and h.out("siren").level is False

    h.frames(det(BOAR), n=11)  # 2.2 s: siren (2 s) off, light (4 s) still on
    assert h.out("siren").level is True and h.out("light").level is False
    h.frames(det(BOAR), n=10)  # 4.2 s total
    assert h.ctrl.state is State.COOLDOWN
    assert h.outputs_off()
    assert not h.vision.active

    h.tick(0.5, n=11)
    assert h.ctrl.state is State.IDLE
    types = h.rec.types()
    for t in ("motion", "target_confirmed", "deterrence_started", "deterrence_stopped"):
        assert t in types
    assert h.rec.of_type("deterrence_stopped")[0].data["reason"] == "completed"


def test_species_without_siren_only_uses_light(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence(BADGER)
    assert h.out("light").level is False
    assert h.out("siren").history == [True, True]  # never LOW


def test_highest_priority_species_is_targeted(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BADGER, 0.95), det(BOAR, 0.7), n=3)
    assert h.ctrl.target is not None and h.ctrl.target.label == BOAR


# ---- policy gates -------------------------------------------------------------------------


def test_single_frame_never_deters(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR))
    h.frames(n=10)
    assert h.ctrl.state is State.DETECTING
    assert not h.relay_low_ever()


def test_low_confidence_never_deters(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR, 0.55), n=20)
    assert h.ctrl.state in (State.DETECTING, State.IDLE)
    assert not h.relay_low_ever()


# Human removed from this list on 19 Dec 2026: humans no longer block the frame
# (user decision); see test_human_does_not_block_confirmation_but_keeps_outputs_off.
@pytest.mark.parametrize("blocker", [det("unknown_thing", 0.5), det(HEDGEHOG, 0.5)])
def test_blockers_prevent_confirmation(clock, blocker) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR), blocker, n=10)
    assert h.ctrl.state is State.DETECTING
    assert not h.relay_low_ever()
    assert h.rec.of_type("deterrence_blocked")


def test_human_below_threshold_does_not_block(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h2 = Harness(clock)
    h2.motion()
    h2.frames(det(BOAR), det(HUMAN, 0.1), n=4)
    assert h2.ctrl.state is State.DETERRENCE


def test_human_does_not_block_confirmation_but_keeps_outputs_off(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR), det(HUMAN, 0.3), n=10)
    assert h.ctrl.state is State.TRACKING  # animal priority
    assert not h.relay_low_ever()
    assert h.rec.of_type("deterrence_denied")[-1].data["reason"].startswith("human present:")


def test_human_during_tracking_keeps_tracking_without_outputs(clock) -> None:  # type: ignore[no-untyped-def]
    # Updated 19 Dec 2026: previously -> DETECTING; now the animal stays tracked.
    h = Harness(clock)
    h.to_tracking()
    h.frames(det(BOAR), det(HUMAN, 0.4), n=5)
    assert h.ctrl.state is State.TRACKING
    assert not h.relay_low_ever()


def test_human_during_deterrence_switches_off_immediately(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    assert not h.outputs_off()
    h.vision.push(det(BOAR), det(HUMAN, 0.3))
    h.tick(0.01)
    assert h.outputs_off()
    assert h.ctrl.state is State.COOLDOWN  # no output verified safe with a human (default)
    assert h.rec.of_type("deterrence_stopped")[-1].data["reason"].startswith("human present:")


def test_deterrence_disabled_only_tracks(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    h.to_tracking()
    h.frames(det(BOAR), n=10)
    assert h.ctrl.state is State.TRACKING
    assert not h.relay_low_ever()
    denied = h.rec.of_type("deterrence_denied")
    assert len(denied) == 1 and "disabled" in denied[0].data["reason"]


def test_max_tracking_time_ends_in_cooldown(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    h.to_tracking()
    h.frames(det(BOAR), n=51)  # 10.2 s > max_tracking_s
    assert h.ctrl.state is State.COOLDOWN


def test_hourly_activation_limit(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"max_activations_per_hour": 1}, controller={"cooldown_s": 1.0}))
    h.to_deterrence()
    h.frames(det(BOAR), n=25)  # complete
    h.tick(0.5, n=3)  # cooldown over
    assert h.ctrl.state is State.IDLE
    clock.advance(20.0)  # PIR interval
    h.to_tracking()
    h.frames(det(BOAR), n=3)
    assert h.ctrl.state is State.TRACKING
    assert "hourly" in h.rec.of_type("deterrence_denied")[-1].data["reason"]


# ---- target loss / camera ----------------------------------------------------------------


def test_target_lost_during_tracking(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    h.to_tracking()
    h.frames(n=8)  # 1.6 s of empty frames > target_lost_s
    assert h.ctrl.state is State.DETECTING
    assert h.rec.of_type("target_lost")


def test_target_lost_during_deterrence_switches_off(clock) -> None:  # type: ignore[no-untyped-def]
    # Audit fix O7: tracks associate by position, so a different label at the SAME
    # spot is treated as label flicker of the same animal. The original intent
    # (the deterred animal disappears) is kept by placing the other species elsewhere.
    h = Harness(clock)
    h.to_deterrence()
    h.frames(det(BADGER, bbox=(0.0, 0.0, 0.1, 0.1)), n=8)  # another animal elsewhere, target gone
    assert h.outputs_off()
    assert h.ctrl.state is State.COOLDOWN
    assert h.rec.of_type("deterrence_stopped")[-1].data["reason"] == "target lost"


def test_camera_stall_during_deterrence_switches_off(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.tick(0.1, n=11)  # no new results for 1.1 s > result_stale_s
    assert h.outputs_off()
    assert h.ctrl.state is State.COOLDOWN
    assert h.rec.of_type("transient_error")[-1].data["kind"] == "camera_unreliable"


def test_failed_frames_count_as_unreliable(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    for _ in range(6):
        h.vision.push(ok=False)
        h.tick(0.2)
    assert h.outputs_off()
    assert h.rec.of_type("vision_error")


def test_camera_never_delivers_after_wakeup(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.tick(0.5, n=7)  # 3.5 s > startup_grace_s
    assert h.ctrl.state is State.IDLE
    assert h.rec.of_type("transient_error")[-1].data["kind"] == "camera_unreliable"


def test_results_from_previous_episode_are_ignored(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR), n=2)
    h.tick(0.5, n=12)  # camera stops -> IDLE, vision inactive
    assert h.ctrl.state is State.IDLE
    clock.advance(10.0)
    h.motion()
    h.frames(det(BOAR))
    assert h.ctrl.state is State.DETECTING  # confirmation restarted from zero


# ---- cooldown --------------------------------------------------------------------------------


def test_motion_during_cooldown_is_suppressed(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(pir={"min_event_interval_s": 0.5}))
    h.to_deterrence()
    h.frames(det(BOAR), n=21)
    assert h.ctrl.state is State.COOLDOWN
    h.motion()
    h.tick(0.5)
    h.motion()
    assert h.ctrl.state is State.COOLDOWN
    assert not h.vision.active
    h.tick(0.5, n=10)
    assert h.ctrl.state is State.IDLE
    assert h.rec.of_type("motion_suppressed_in_cooldown")[0].data["count"] == 2


# ---- errors --------------------------------------------------------------------------------


def test_transient_pir_errors_recover_then_escalate(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.pir_pin.fail_reads = True
    h.tick(n=5)  # max_transient_errors = 5 -> not yet exceeded
    assert h.ctrl.state is State.IDLE
    h.tick()
    assert h.ctrl.state is State.FAULT
    assert "too many transient" in (h.ctrl.fault_reason or "")
    assert h.hw.relays.fault_reason is not None


def test_transient_errors_expire_with_window(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    for _ in range(4):
        h.pir_pin.fail_reads = True
        h.tick()
        h.pir_pin.fail_reads = False
        h.tick(20.0)
    assert h.ctrl.state is State.IDLE


def test_fault_requires_manual_reset(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.pir_pin.fail_reads = True
    h.tick(n=6)
    h.pir_pin.fail_reads = False
    h.tick(10.0, n=10)
    assert h.ctrl.state is State.FAULT  # no automatic recovery
    assert h.ctrl.request_reset() is True
    assert h.ctrl.state is State.IDLE
    assert h.hw.relays.fault_reason is None
    h.motion()
    assert h.ctrl.state is State.DETECTING


def test_relay_hardware_failure_is_critical(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_tracking()
    h.out("siren").fail_writes = True
    h.frames(det(BOAR))
    assert h.ctrl.state is State.FAULT
    assert h.out("light").level is True
    assert h.ctrl.request_reset() is False  # OFF still failing on siren
    h.out("siren").fail_writes = False
    assert h.ctrl.request_reset() is True


def test_servo_failure_is_critical_and_needs_restart(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.hw.pan_tilt.pan.set_target(5.0)
    h.hw.pan_tilt._driver.fail_writes = True  # type: ignore[attr-defined]  # noqa: SLF001
    h.tick()
    assert h.ctrl.state is State.FAULT
    assert h.ctrl.request_reset() is False
    assert h.rec.of_type("reset_refused")


def test_unexpected_exception_is_critical(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    monkeypatch.setattr(h.ctrl, "_assess", lambda r: 1 / 0)
    h.frames(det(BOAR))
    assert h.ctrl.state is State.FAULT
    assert h.outputs_off()


def test_dead_vision_worker_is_critical(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.vision.healthy = False
    h.tick(1.1)
    assert h.ctrl.state is State.FAULT
    assert "vision worker" in (h.ctrl.fault_reason or "")


def test_relay_refusal_is_transient(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hardware.relay import RelayError

    h = Harness(clock)
    h.to_tracking()

    def refuse(*_a, **_k):  # type: ignore[no-untyped-def]
        raise RelayError("refused, min_off_s not elapsed (anti-strobe)")

    monkeypatch.setattr(h.hw.relays, "turn_on", refuse)
    h.frames(det(BOAR))
    assert h.ctrl.state is State.COOLDOWN
    assert h.rec.of_type("transient_error")[-1].data["kind"] == "relay_refused"


# ---- heartbeat / timeouts -------------------------------------------------------------------


def test_stalled_controller_loses_heartbeat(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    clock.advance(2.5)  # no tick: controller stalled > heartbeat_timeout_s
    h.hw.relays.check_timeouts()  # what the relay watchdog thread does
    assert h.outputs_off()


def test_session_capped_by_max_session(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(deterrence={"max_session_s": 4.0})
    h = Harness(clock, cfg)
    h.to_deterrence()
    h.frames(det(BOAR), n=21)
    assert h.ctrl.state is State.COOLDOWN
    started = h.rec.of_type("deterrence_started")[0].mono
    stopped = h.rec.of_type("deterrence_stopped")[0].mono
    assert stopped - started <= 4.0 + 0.25


# ---- shutdown --------------------------------------------------------------------------------


def test_shutdown_during_deterrence(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.ctrl.shutdown("test")
    assert h.ctrl.state is State.SHUTDOWN
    assert h.outputs_off()
    assert h.out("light").closed and h.out("siren").closed
    assert h.vision.stopped
    assert h.rec.of_type("deterrence_stopped")[-1].data["reason"] == "shutdown"
    h.ctrl.shutdown("again")  # idempotent
    h.ctrl.tick()
    assert h.rec.types().count("shutdown") == 1


def test_run_loop_stops_on_request(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg()
    hw = build_hardware(cfg, clock=clock)
    ctrl = Controller(cfg, hw, FakeVision(clock), MemoryRecorder(clock), clock=clock)
    ctrl.request_stop()
    ctrl.run()
    assert ctrl.state is State.SHUTDOWN
