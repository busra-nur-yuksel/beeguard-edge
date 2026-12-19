"""Human detection behaviour (user decision, 19 Dec 2026).

* A human alone never switches the projector or the siren on.
* Human tracking, human notification and animal deterrence are independent.
* Animal tracking has priority when a human and an animal are both visible.
* With a human in view an output may only run if its human-safety conditions
  were verified (Stage 6); otherwise exactly that output is switched off.
* Real-hardware permissions stay off by default.
"""

from __future__ import annotations

import pytest

from config import ConfigError, load_config
from core.controller import State
from core.policy import HumanSighting, beam_distance, human_safe_outputs

from .helpers import BOAR, HUMAN, Harness, det, sim_cfg
from .sim_world import Body, WorldSim
from .test_safety_fixes import live_harness, servo_writes

FAR = (0.0, 0.0, 0.1, 0.2)  # human far from the boresight (0.5, 0.5): distance 0.5
NEAR = (0.45, 0.3, 0.55, 0.7)  # human across the boresight: distance 0


def validated(**extra):  # type: ignore[no-untyped-def]
    return {"light_with_human_validated": True, "siren_with_human_validated": True, **extra}


# ---- pure policy -----------------------------------------------------------------------------


def test_beam_distance() -> None:
    assert beam_distance(0.5, 0.5, NEAR) == 0.0
    assert beam_distance(0.5, 0.5, FAR) == pytest.approx(0.5)


def test_no_output_is_safe_with_a_human_until_verified() -> None:
    cfg = sim_cfg()
    safe = human_safe_outputs((HumanSighting(0.9, FAR),), True, cfg.human_safety, cfg.aiming)
    assert safe["light"][0] is False and "Stage 6" in safe["light"][1]
    assert safe["siren"][0] is False and "Stage 6" in safe["siren"][1]
    assert human_safe_outputs((), False, cfg.human_safety, cfg.aiming)["light"][0] is True


def test_verified_projector_still_needs_beam_clearance() -> None:
    cfg = sim_cfg(human_safety=validated())
    far = human_safe_outputs((HumanSighting(0.9, FAR),), True, cfg.human_safety, cfg.aiming)
    near = human_safe_outputs((HumanSighting(0.9, NEAR),), True, cfg.human_safety, cfg.aiming)
    assert far["light"][0] and far["siren"][0]
    assert not near["light"][0] and "beam" in near["light"][1] and near["siren"][0]


def test_defaults_keep_everything_conservative() -> None:
    cfg = load_config()
    hs = cfg.human_safety
    assert not hs.light_with_human_validated and not hs.siren_with_human_validated
    assert not hs.share_images and not cfg.permissions.human_tracking
    assert hs.notify_min_confidence >= cfg.vision.human_min_confidence


@pytest.mark.parametrize("bad", [{"notify_min_confidence": 0.1}, {"light_beam_clearance": 0.0}])
def test_invalid_human_safety_config(bad) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError):
        sim_cfg(human_safety=bad)


def test_removed_freeze_on_human_key_is_rejected() -> None:
    with pytest.raises(ConfigError, match="freeze_on_human"):
        sim_cfg(aiming={"freeze_on_human": True})


# ---- human alone -----------------------------------------------------------------------------


def test_human_alone_never_actuates_even_when_verified(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety=validated()))
    h.motion()
    h.frames(det(HUMAN, 0.95, FAR), n=40)
    assert not h.relay_low_ever()
    assert not h.rec.of_type("deterrence_started")
    assert h.ctrl.state is not State.TRACKING  # a human is never a target


def test_human_is_followed_when_tracking_is_allowed(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    sim = WorldSim(h)
    sim.add(Body(HUMAN, az=8.0, el=0.0, confidence=0.8))
    h.motion()
    sim.run(3.0)
    assert h.ctrl.human_tracking_allowed
    assert h.hw.pan_tilt.pan.current_logical > 5.0  # camera follows the person
    assert not h.relay_low_ever()


def test_human_tracking_can_be_disabled_independently(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety={"track": False}))
    sim = WorldSim(h)
    sim.add(Body(HUMAN, az=8.0, el=0.0, confidence=0.8))
    h.motion()
    sim.run(3.0)
    assert abs(h.hw.pan_tilt.pan.current_logical) < 1e-6  # holds position
    assert h.rec.of_type("human_detected")  # notification is independent of tracking


def test_real_hardware_needs_the_human_tracking_permission(clock, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    h = live_harness(clock, monkeypatch, permissions={"servo_motion": True})
    assert not h.ctrl.human_tracking_allowed
    writes = servo_writes(h)
    sim = WorldSim(h)
    sim.add(Body(HUMAN, az=8.0, el=0.0, confidence=0.8))
    h.motion()
    sim.run(3.0)
    assert servo_writes(h) == writes  # no motion towards a person without the permission
    h2 = live_harness(clock, monkeypatch, permissions={"servo_motion": True, "human_tracking": True})
    assert h2.ctrl.human_tracking_allowed


# ---- human and animal ------------------------------------------------------------------------


def test_animal_is_deterred_with_verified_outputs_and_a_distant_human(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety=validated()))
    h.motion()
    h.frames(det(BOAR), det(HUMAN, 0.8, FAR), n=8)
    assert h.ctrl.state is State.DETERRENCE
    started = h.rec.of_type("deterrence_started")[-1].data
    assert started["light_s"] > 0 and started["siren_s"] > 0


def test_human_near_the_beam_removes_only_the_projector(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety=validated()))
    h.motion()
    h.frames(det(BOAR), det(HUMAN, 0.8, NEAR), n=8)
    assert h.ctrl.state is State.DETERRENCE
    started = h.rec.of_type("deterrence_started")[-1].data
    assert started["light_s"] == 0 and started["siren_s"] > 0
    assert h.out("light").level is True  # projector never switched on


def test_human_during_deterrence_switches_off_only_the_unverified_output(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety={"siren_with_human_validated": True}))
    h.to_deterrence()
    assert h.out("light").level is False and h.out("siren").level is False
    h.frames(det(BOAR), det(HUMAN, 0.8, FAR))
    assert h.ctrl.state is State.DETERRENCE  # continues: the siren is verified
    assert h.out("light").level is True and h.out("siren").level is False
    stopped = h.rec.of_type("deterrence_output_stopped")
    assert [e.data["output"] for e in stopped] == ["light"]
    h.frames(det(BOAR), n=3)  # human leaves: the projector stays off (no strobe)
    assert h.out("light").level is True
    h.frames(det(BOAR), det(HUMAN, 0.8, FAR), n=20)
    assert h.outputs_off()
    reason = h.rec.of_type("deterrence_stopped")[-1].data["reason"]
    assert "human safety" in reason or reason == "completed"


def test_human_during_deterrence_without_verification_stops_everything(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.frames(det(BOAR), det(HUMAN, 0.8, FAR))
    assert h.outputs_off() and h.ctrl.state is State.COOLDOWN


def test_unchecked_frame_still_ends_deterrence_with_verified_outputs(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(human_safety=validated(),
                  vision={"human_model": {"enabled": True, "path": "models/yolo11n.pt"}})
    h = Harness(clock, cfg)
    h.motion()
    for _ in range(8):
        h.vision.push(det(BOAR), human_checked=True)
        h.tick(0.2)
    assert h.ctrl.state is State.DETERRENCE
    h.vision.push(det(BOAR), human_checked=False)  # safety cannot be verified on this frame
    h.tick(0.2)
    assert h.outputs_off()


def test_no_search_sweep_while_a_human_is_present(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    h.to_tracking()
    h.frames(det(BOAR), det(HUMAN, 0.8, FAR), n=2)
    h.frames(det(HUMAN, 0.8, FAR), n=12)  # boar gone, human still there
    finished = h.rec.of_type("search_finished")
    started = h.rec.of_type("search_started")
    assert not started or (finished and finished[-1].data.get("reason") == "human present")


# ---- notification ----------------------------------------------------------------------------


def test_human_notification_respects_its_threshold_and_has_no_position(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}, controller={"detecting_timeout_s": 20.0}))
    h.motion()
    h.frames(det(HUMAN, 0.3), n=3)  # safety reacts, but below the notification threshold
    assert h.ctrl.human_present and not h.rec.of_type("human_detected")
    h.frames(det(HUMAN, 0.7), n=3)
    events = h.rec.of_type("human_detected")
    assert len(events) == 1  # once per presence episode
    assert set(events[0].data) <= {"human_episode_id", "state", "confidence", "during_deterrence"}  # no bbox / image
    h.frames(n=30, dt=0.2)  # 6 s of human-free frames
    assert not h.ctrl.human_present
    cleared = h.rec.of_type("human_cleared")
    assert len(cleared) == 1 and cleared[0].data["max_confidence"] == 0.7


def test_human_notification_can_be_disabled_independently(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety={"notify": False}))
    h.motion()
    h.frames(det(HUMAN, 0.9), n=5)
    assert h.ctrl.human_present and not h.rec.of_type("human_detected")


def test_human_detected_during_deterrence_is_flagged(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(human_safety={"siren_with_human_validated": True}))
    h.to_deterrence()
    h.frames(det(BOAR), det(HUMAN, 0.8, FAR))
    assert h.rec.of_type("human_detected")[-1].data["during_deterrence"] is True
