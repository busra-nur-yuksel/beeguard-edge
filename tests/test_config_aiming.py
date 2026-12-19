"""Stage 4 configuration: tracking, aiming, search, telemetry."""

from __future__ import annotations

import pytest

from config import ConfigError, load_config, parse_config

from .helpers import sim_cfg, sim_raw


def test_defaults_are_placeholders_and_uncalibrated() -> None:
    cfg = load_config()
    a = cfg.aiming
    assert a.calibrated is False
    assert (a.hfov_deg, a.vfov_deg, a.pan_sign, a.tilt_sign) == (62.2, 48.8, 1, 1)
    assert a.deadband_deg < a.resume_deg < a.on_target_deg
    assert a.home_on_idle and a.human_hold_s >= 1.0
    assert cfg.events.telemetry_interval_s == 1.0
    assert cfg.unvalidated_aiming_items() == []  # deterrence disabled -> not required


def test_aiming_listed_as_unvalidated_when_deterring() -> None:
    assert sim_cfg().unvalidated_aiming_items() == ["aiming.calibrated"]


def test_field_profile_requires_aiming_calibration() -> None:
    raw = sim_raw(system={"profile": "field"}, vision={"human_detection_validated": True})
    for ch in raw["relay"]["channels"].values():
        ch["validated"] = True
    raw["servo"]["pan"]["validated"] = raw["servo"]["tilt"]["validated"] = True
    for sp in raw["deterrence"]["species"].values():
        sp["validated"] = True
    with pytest.raises(ConfigError, match="aiming.calibrated"):
        parse_config(raw)
    raw["aiming"] = {"calibrated": True}
    raw["bridge"]["backend_url"] = "https://backend.example"  # field profile: https (Stage 5)
    assert parse_config(raw).aiming.calibrated


def test_controller_uses_calibration_flag_for_live_policy(clock) -> None:  # type: ignore[no-untyped-def]
    from core.controller import Controller

    from .helpers import Harness

    h = Harness(clock)
    live = sim_cfg(system={"mode": "real", "dry_run": False})
    ctrl = Controller(live, h.hw, h.vision, h.rec, clock=clock)
    assert "aiming not calibrated (Stage 4)" in ctrl._policy.live_blockers()  # noqa: SLF001


@pytest.mark.parametrize(
    "sections, message",
    [
        ({"aiming": {"hfov_deg": 200.0}}, "hfov_deg"),
        ({"aiming": {"aim_x": 1.5}}, "aim_x"),
        ({"aiming": {"pan_sign": 2}}, "pan_sign"),
        ({"aiming": {"pan_gain": 1.5}}, "overshoot"),
        ({"aiming": {"pan_gain": 0.0}}, "pan_gain"),
        ({"aiming": {"resume_deg": 0.5}}, "resume_deg must be >= deadband"),
        ({"aiming": {"resume_deg": 3.0}}, "resume_deg must be < on_target"),
        ({"aiming": {"max_step_deg": 0.0}}, "max_step_deg"),
        ({"aiming": {"on_target_frames": 0}}, "on_target_frames"),
        ({"aiming": {"max_off_target_s": 30.0}}, "max_session_s"),
        ({"aiming": {"focus": 1}}, "unknown key"),
        ({"tracking": {"assoc_max_dist": 0.0}}, "assoc_max_dist"),
        ({"tracking": {"switch_hold_frames": 0}}, "switch_hold_frames"),
        ({"tracking": {"smoothing": 0.0}}, "smoothing"),
        ({"tracking": {"weight_center": -1.0}}, "weight_center"),
        ({"search": {"speed_dps": 0.0}}, "speed_dps"),
        ({"search": {"timeout_s": 0.0}}, "timeout_s"),
        ({"events": {"telemetry_interval_s": 0.0}}, "telemetry_interval_s"),
    ],
)
def test_invalid_stage4_values_rejected(sections, message) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError, match=message):
        parse_config(sim_raw(**sections))
