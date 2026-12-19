from __future__ import annotations

import pytest

from config import ConfigError, load_config, parse_config
from core.deterrence import DeterrenceSession
from core.faults import TransientErrorTracker
from core.policy import Candidate, DeterrencePolicy, TargetConfirmer, assess_result
from hardware.factory import build_hardware
from hardware.relay import RelayError
from vision.types import VisionResult

from .helpers import BADGER, BOAR, HEDGEHOG, HUMAN, det, sim_cfg, sim_raw


def result(*detections) -> VisionResult:  # type: ignore[no-untyped-def]
    return VisionResult(1, 0.0, 0.0, True, tuple(detections))


# ---- config (Stage 2 sections) --------------------------------------------------


def test_default_config_cannot_deter() -> None:
    cfg = load_config()
    assert cfg.deterrence.enabled is False
    assert cfg.deterrence.species == {}
    assert cfg.vision.human_detection_validated is False
    assert cfg.events.store_human_images is False
    assert cfg.unvalidated_policy_items() == []  # deterrence off -> nothing to validate


def test_policy_items_listed_when_deterrence_enabled() -> None:
    cfg = sim_cfg()
    assert set(cfg.unvalidated_policy_items()) == {
        f"deterrence.species.{BOAR}",
        f"deterrence.species.{BADGER}",
        "vision.human_detection_validated",
    }


def test_field_profile_refused_with_unvalidated_policy() -> None:
    raw = sim_raw(system={"profile": "field"})
    for ch in raw["relay"]["channels"].values():
        ch["validated"] = True
    raw["servo"]["pan"]["validated"] = raw["servo"]["tilt"]["validated"] = True
    with pytest.raises(ConfigError, match="deterrence.species"):
        parse_config(raw)


@pytest.mark.parametrize(
    "sections, message",
    [
        ({"vision": {"confirm_frames": 1}}, "single frame"),
        ({"vision": {"source": "camera"}}, "vision.source"),
        ({"vision": {"human_min_confidence": 0.0}}, "human_min_confidence"),
        ({"vision": {"human_labels": [""]}}, "human_labels"),
        ({"controller": {"loop_period_s": 0}}, "loop_period_s"),
        ({"controller": {"max_transient_errors": 0}}, "max_transient_errors"),
        ({"deterrence": {"max_activations_per_hour": 0}}, "max_activations_per_hour"),
        ({"deterrence": {"max_session_s": 3.0}}, "max_session_s"),
        ({"events": {"store_human_images": True}}, "not implemented"),
        ({"relay": {"heartbeat_timeout_s": 0.05}}, "heartbeat_timeout_s"),
    ],
)
def test_invalid_stage2_values_rejected(sections, message) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError, match=message):
        parse_config(sim_raw(**sections))


@pytest.mark.parametrize(
    "species, message",
    [
        ({"person": {"allowed": True, "light_s": 1.0}}, "human label"),
        ({"fox": {"allowed": True}}, "light_s or siren_s"),
        ({"fox": {"allowed": True, "light_s": 11.0}}, "max_on_s"),
        ({"fox": {"allowed": True, "siren_s": 1.0, "min_confidence": 0.1}}, "human_min_confidence"),
        ({"fox": {"allowed": True, "siren_s": 1.0, "min_confidence": 1.5}}, "min_confidence"),
        ({"fox": {"allowed": True, "siren_s": 1.0, "volume": 3}}, "unknown key"),
    ],
)
def test_invalid_species_rejected(species, message) -> None:  # type: ignore[no-untyped-def]
    raw = sim_raw()
    raw["deterrence"]["species"] = species
    with pytest.raises(ConfigError, match=message):
        parse_config(raw)


# ---- assessment ------------------------------------------------------------------


def test_assess_classifies_detections() -> None:
    cfg = sim_cfg()
    a = assess_result(result(det(BOAR, 0.9), det(BADGER, 0.95)), cfg.vision, cfg.deterrence.species)
    assert not a.blocked
    assert [c.label for c in a.candidates] == [BOAR, BADGER]  # priority before confidence


@pytest.mark.parametrize(
    "d, reason",
    [
        (det("cat", 0.3), "unknown:cat"),
        (det(HEDGEHOG, 0.4), "protected:hedgehog"),
    ],
)
def test_assess_blockers(d, reason) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg()
    a = assess_result(result(det(BOAR), d), cfg.vision, cfg.deterrence.species)
    assert a.block_reason == reason


def test_humans_are_reported_separately_not_as_a_block() -> None:
    # Updated 19 Dec 2026: humans no longer block (user decision); they are listed.
    cfg = sim_cfg()
    a = assess_result(result(det(BOAR), det(HUMAN, 0.25), det(HUMAN, 0.7)), cfg.vision,
                      cfg.deterrence.species)
    assert not a.blocked and a.best is not None and a.best.label == BOAR
    assert a.human_present and [h.confidence for h in a.humans] == [0.7, 0.25]
    b = assess_result(result(det("cat", 0.9), det(HUMAN, 0.3)), cfg.vision, cfg.deterrence.species)
    assert b.block_reason == "unknown:cat" and b.human_present


def test_weak_detections_are_ignored_not_blocking() -> None:
    cfg = sim_cfg()
    a = assess_result(
        result(det(BOAR, 0.5), det(HUMAN, 0.1), det("cat", 0.1)), cfg.vision, cfg.deterrence.species
    )
    assert not a.blocked and a.candidates == ()


# ---- confirmation ------------------------------------------------------------------


def _assess(*detections):  # type: ignore[no-untyped-def]
    cfg = sim_cfg()
    return assess_result(result(*detections), cfg.vision, cfg.deterrence.species)


def test_confirmer_needs_consecutive_frames() -> None:
    c = TargetConfirmer(confirm_frames=3, max_missed_frames=1)
    assert c.update(_assess(det(BOAR))) is None
    assert c.update(_assess()) is None  # one miss tolerated
    assert c.update(_assess(det(BOAR))) is None
    target = c.update(_assess(det(BOAR)))
    assert target is not None and target.label == BOAR


def test_confirmer_resets_after_too_many_misses() -> None:
    c = TargetConfirmer(confirm_frames=3, max_missed_frames=1)
    c.update(_assess(det(BOAR)))
    c.update(_assess(det(BOAR)))
    c.update(_assess())
    c.update(_assess())
    assert c.update(_assess(det(BOAR))) is None
    assert c.hits == 1


def test_confirmer_restarts_on_species_change_and_block() -> None:
    c = TargetConfirmer(confirm_frames=2, max_missed_frames=0)
    c.update(_assess(det(BOAR)))
    assert c.update(_assess(det(BADGER, 0.9))) is None
    c.update(_assess(det(BADGER)))
    c2 = TargetConfirmer(confirm_frames=2, max_missed_frames=0)
    c2.update(_assess(det(BOAR)))
    c2.update(_assess(det(BOAR), det("cat", 0.9)))  # an unknown animal still resets
    assert c2.hits == 0
    c3 = TargetConfirmer(confirm_frames=2, max_missed_frames=0)
    c3.update(_assess(det(BOAR)))
    assert c3.update(_assess(det(BOAR), det(HUMAN, 0.9))) is not None  # human: animal priority


# ---- decision ------------------------------------------------------------------------


def _target(cfg, label: str = BOAR) -> Candidate:  # type: ignore[no-untyped-def]
    return Candidate(label, 0.9, (0, 0, 1, 1), cfg.deterrence.species[label])


def test_decision_allows_in_mock_mode(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg()
    d = DeterrencePolicy(cfg, clock=clock).decide(_target(cfg))
    assert d.allowed and (d.light_s, d.siren_s) == (4.0, 2.0)


def test_decision_denied_when_disabled(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(deterrence={"enabled": False})
    assert not DeterrencePolicy(cfg, clock=clock).decide(_target(cfg)).allowed


def test_live_hardware_requires_every_validation(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(system={"mode": "real", "dry_run": False})
    policy = DeterrencePolicy(cfg, aiming_calibrated=False, clock=clock)
    d = policy.decide(_target(cfg))
    assert not d.allowed
    for item in ("relay.channels.light", "servo.pan", f"deterrence.species.{BOAR}",
                 "vision.human_detection_validated", "aiming not calibrated"):
        assert item in d.reason


def test_live_hardware_allowed_only_when_fully_validated(clock) -> None:  # type: ignore[no-untyped-def]
    # Audit fix Y5: besides all validations, real outputs now need explicit,
    # separate permissions (previously "fully validated" alone was enough).
    raw = sim_raw(system={"mode": "real", "dry_run": False}, vision={"human_detection_validated": True})
    for ch in raw["relay"]["channels"].values():
        ch["validated"] = True
    raw["servo"]["pan"]["validated"] = raw["servo"]["tilt"]["validated"] = True
    for sp in raw["deterrence"]["species"].values():
        sp["validated"] = True
    cfg = parse_config(raw)
    assert not DeterrencePolicy(cfg, aiming_calibrated=False, clock=clock).decide(_target(cfg)).allowed
    denied = DeterrencePolicy(cfg, aiming_calibrated=True, clock=clock).decide(_target(cfg))
    assert not denied.allowed and "no output permitted" in denied.reason
    raw["permissions"] = {"light": True, "siren": True, "siren_environment_validated": True}
    cfg = parse_config(raw)
    assert DeterrencePolicy(cfg, aiming_calibrated=True, clock=clock).decide(_target(cfg)).allowed


def test_dry_run_real_mode_is_not_live(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(system={"mode": "real", "dry_run": True})
    assert DeterrencePolicy(cfg, clock=clock).live_blockers() == []


def test_hourly_window_slides(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(deterrence={"max_activations_per_hour": 2})
    policy = DeterrencePolicy(cfg, clock=clock)
    policy.record_activation()
    clock.advance(1000)
    policy.record_activation()
    assert not policy.decide(_target(cfg)).allowed
    clock.advance(2700)
    assert policy.decide(_target(cfg)).allowed


# ---- deterrence session ------------------------------------------------------------------


def _session(clock, max_session_s: float = 15.0):  # type: ignore[no-untyped-def]
    hw = build_hardware(sim_cfg(), clock=clock)
    hw.relays.open()
    session = DeterrenceSession(
        {"light": hw.projector, "siren": hw.siren}, max_session_s=max_session_s, clock=clock
    )
    return session, hw


def test_session_runs_outputs_for_their_own_durations(clock) -> None:  # type: ignore[no-untyped-def]
    session, hw = _session(clock)
    session.start(BOAR, {"light": 4.0, "siren": 2.0})
    clock.advance(2.0)
    session.update()
    assert hw.projector.is_active and not hw.siren.is_active
    assert not session.finished()
    clock.advance(2.0)
    session.update()
    assert session.finished()
    assert not hw.projector.is_active


def test_session_start_failure_switches_everything_off(clock) -> None:  # type: ignore[no-untyped-def]
    session, hw = _session(clock)
    hw.relays._outputs["siren"].fail_writes = True  # noqa: SLF001
    with pytest.raises(RelayError):
        session.start(BOAR, {"light": 4.0, "siren": 2.0})
    assert not hw.projector.is_active
    assert not session.running


def test_session_requires_an_output(clock) -> None:  # type: ignore[no-untyped-def]
    session, _ = _session(clock)
    with pytest.raises(ValueError):
        session.start(BOAR, {"light": 0.0, "siren": 0.0})


def test_session_finished_when_relay_watchdog_switched_off(clock) -> None:  # type: ignore[no-untyped-def]
    session, hw = _session(clock)
    session.start(BOAR, {"light": 4.0})
    hw.relays.turn_off("light", "watchdog")
    assert session.finished()


# ---- transient error tracker ---------------------------------------------------------------


def test_transient_tracker_window(clock) -> None:  # type: ignore[no-untyped-def]
    t = TransientErrorTracker(max_errors=2, window_s=10.0, clock=clock)
    assert not t.add() and not t.add()
    clock.advance(11.0)
    assert not t.add() and t.count() == 1
    assert not t.add()
    assert t.add()
