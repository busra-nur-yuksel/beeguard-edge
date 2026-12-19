from __future__ import annotations

import copy

import pytest

from config import ConfigError, load_config, parse_config


def test_default_file_loads_with_safe_defaults() -> None:
    cfg = load_config()
    assert cfg.system.mode == "mock"
    assert cfg.system.dry_run is True
    assert cfg.system.profile == "prototype"
    assert cfg.actuators_live is False
    assert cfg.uses_real_inputs is False


def test_default_wiring_matches_documented_hardware() -> None:
    """Guards the verified pin assignments from CLAUDE.md against accidental edits."""
    cfg = load_config()
    assert cfg.pir.pin == 27
    assert cfg.relay.channels["light"].pin == 17
    assert cfg.relay.channels["siren"].pin == 22
    assert cfg.relay.active_low is True
    assert cfg.servo.i2c_bus == 1
    assert cfg.servo.address == 0x40
    assert cfg.servo.pan.channel == 0
    assert cfg.servo.tilt.channel == 1


def test_default_servo_limits_are_the_unloaded_test_range() -> None:
    cfg = load_config()
    for axis in (cfg.servo.pan, cfg.servo.tilt):
        assert (axis.min_angle_deg, axis.center_angle_deg, axis.max_angle_deg) == (75.0, 90.0, 105.0)
        assert axis.validated is False


def test_everything_unvalidated_by_default(cfg) -> None:  # type: ignore[no-untyped-def]
    assert set(cfg.unvalidated_items()) == {
        "relay.channels.light",
        "relay.channels.siren",
        "servo.pan",
        "servo.tilt",
    }


def test_field_profile_refused_while_unvalidated(raw_config) -> None:  # type: ignore[no-untyped-def]
    raw_config["system"]["profile"] = "field"
    with pytest.raises(ConfigError, match="unvalidated"):
        parse_config(raw_config)


def test_field_profile_allowed_when_all_validated(raw_config) -> None:  # type: ignore[no-untyped-def]
    raw_config["system"]["profile"] = "field"
    for ch in raw_config["relay"]["channels"].values():
        ch["validated"] = True
    raw_config["servo"]["pan"]["validated"] = True
    raw_config["servo"]["tilt"]["validated"] = True
    # Stage 5 (19 Dec 2026): the field profile also requires an https backend.
    raw_config["bridge"]["backend_url"] = "https://backend.example"
    assert parse_config(raw_config).system.profile == "field"


def test_field_profile_requires_https_backend(raw_config) -> None:  # type: ignore[no-untyped-def]
    raw_config["system"]["profile"] = "field"
    for ch in raw_config["relay"]["channels"].values():
        ch["validated"] = True
    raw_config["servo"]["pan"]["validated"] = raw_config["servo"]["tilt"]["validated"] = True
    with pytest.raises(ConfigError, match="https"):
        parse_config(raw_config)
    raw_config["bridge"].update(backend_url="https://backend.example", assume_clock_synced_if_unknown=True)
    with pytest.raises(ConfigError, match="assume_clock_synced"):
        parse_config(raw_config)


def test_actuators_live_only_when_real_and_not_dry_run(raw_config) -> None:  # type: ignore[no-untyped-def]
    raw_config["system"]["mode"] = "real"
    assert parse_config(copy.deepcopy(raw_config)).actuators_live is False
    raw_config["system"]["dry_run"] = False
    assert parse_config(raw_config).actuators_live is True


def test_mock_mode_never_live_even_without_dry_run(raw_config) -> None:  # type: ignore[no-untyped-def]
    raw_config["system"]["dry_run"] = False
    assert parse_config(raw_config).actuators_live is False


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r["system"].update(mode="live"), "system.mode"),
        (lambda r: r["system"].update(typo_key=1), "unknown key"),
        (lambda r: r["pir"].update(pin=17), "unique"),
        (lambda r: r["pir"].update(pin=2), "I2C"),
        (lambda r: r["pir"].update(pin=40), "BCM"),
        (lambda r: r["pir"].update(pin="27"), "integer"),
        (lambda r: r["relay"]["channels"].pop("siren"), "missing"),
        (lambda r: r["relay"]["channels"]["light"].update(max_on_s=0), "max_on_s"),
        (lambda r: r["relay"]["channels"]["light"].update(max_on_s=float("inf")), "finite"),
        (lambda r: r["relay"]["channels"]["light"].update(max_on_s=True), "number"),
        (lambda r: r["relay"].update(watchdog_period_s=60.0), "watchdog_period_s"),
        (lambda r: r["servo"]["pan"].update(min_angle_deg=110.0), "min_angle_deg"),
        (lambda r: r["servo"]["pan"].update(center_angle_deg=120.0), "center_angle_deg"),
        (lambda r: r["servo"]["pan"].update(max_angle_deg=200.0), "actuation_range"),
        (lambda r: r["servo"]["pan"].update(max_speed_dps=0.0), "max_speed_dps"),
        (lambda r: r["servo"]["tilt"].update(channel=0), "differ"),
        (lambda r: r["servo"].update(shutdown_behavior="drop"), "shutdown_behavior"),
        (lambda r: r["servo"].update(frequency_hz=5000), "frequency"),
    ],
)
def test_invalid_values_rejected(raw_config, mutate, message) -> None:  # type: ignore[no-untyped-def]
    mutate(raw_config)
    with pytest.raises(ConfigError, match=message):
        parse_config(raw_config)


def test_missing_file_reports_config_error(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_invalid_toml_reports_config_error(tmp_path) -> None:  # type: ignore[no-untyped-def]
    bad = tmp_path / "bad.toml"
    bad.write_text("[system\nmode = ", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(bad)
