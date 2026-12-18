"""Typed, validated BeeGuard configuration loaded from TOML.

Loading a config never touches hardware. Unknown keys are rejected so that
typos cannot silently fall back to defaults.
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "configs" / "default.toml"

VALID_MODES = ("mock", "real")
VALID_PROFILES = ("prototype", "field")
VALID_SHUTDOWN_BEHAVIORS = ("hold", "release")
VALID_PIN_FACTORIES = ("lgpio", "default")
REQUIRED_RELAY_CHANNELS = ("light", "siren")
I2C_PINS = (2, 3)  # BCM SDA/SCL of I2C bus 1, used by the PCA9685 HAT


class ConfigError(ValueError):
    """Raised when the configuration is missing, malformed or unsafe."""


@dataclass(frozen=True)
class SystemConfig:
    mode: str = "mock"
    dry_run: bool = True
    profile: str = "prototype"
    log_level: str = "INFO"
    gpio_pin_factory: str = "lgpio"


@dataclass(frozen=True)
class PirConfig:
    name: str = "pir_main"
    pin: int = 27
    pull_down: bool = True
    debounce_s: float = 0.05
    min_event_interval_s: float = 10.0
    warmup_s: float = 10.0
    stuck_active_warn_s: float = 120.0
    poll_interval_s: float = 0.05


@dataclass(frozen=True)
class RelayChannelConfig:
    name: str
    pin: int
    max_on_s: float
    min_off_s: float = 2.0
    validated: bool = False


@dataclass(frozen=True)
class RelayConfig:
    channels: dict[str, RelayChannelConfig]
    active_low: bool = True
    watchdog_period_s: float = 0.1
    heartbeat_timeout_s: float = 2.0


@dataclass(frozen=True)
class ServoAxisConfig:
    channel: int
    min_angle_deg: float
    max_angle_deg: float
    center_angle_deg: float = 90.0
    max_speed_dps: float = 30.0
    deadband_deg: float = 0.5
    inverted: bool = False
    min_pulse_us: int = 750
    max_pulse_us: int = 2250
    actuation_range_deg: float = 180.0
    validated: bool = False


@dataclass(frozen=True)
class ServoConfig:
    pan: ServoAxisConfig
    tilt: ServoAxisConfig
    i2c_bus: int = 1
    address: int = 0x40
    frequency_hz: int = 50
    shutdown_behavior: str = "hold"
    update_interval_s: float = 0.02


@dataclass(frozen=True)
class BeeGuardConfig:
    system: SystemConfig
    pir: PirConfig
    relay: RelayConfig
    servo: ServoConfig
    source: str = field(default="<memory>", compare=False)

    @property
    def uses_real_inputs(self) -> bool:
        """Sensors (PIR) use real GPIO."""
        return self.system.mode == "real"

    @property
    def actuators_live(self) -> bool:
        """Relays and servos are physically driven."""
        return self.system.mode == "real" and not self.system.dry_run

    def unvalidated_items(self) -> list[str]:
        """Safety-relevant items not yet confirmed by physical tests."""
        items = [f"relay.channels.{c.name}" for c in self.relay.channels.values() if not c.validated]
        for axis_name, axis in (("pan", self.servo.pan), ("tilt", self.servo.tilt)):
            if not axis.validated:
                items.append(f"servo.{axis_name}")
        return items


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------

_MISSING = object()


def _take(table: dict[str, Any], key: str, kind: type, where: str, default: Any = _MISSING) -> Any:
    if key not in table:
        if default is _MISSING:
            raise ConfigError(f"{where}.{key} is required")
        return default
    value = table.pop(key)
    if kind is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}.{key} must be a number, got {value!r}")
        value = float(value)
        if not math.isfinite(value):
            raise ConfigError(f"{where}.{key} must be finite")
        return value
    if kind is int and isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be an integer, got {value!r}")
    if not isinstance(value, kind):
        names = {int: "an integer", bool: "a boolean (true/false)", str: "a string"}
        raise ConfigError(f"{where}.{key} must be {names.get(kind, kind.__name__)}, got {value!r}")
    return value


def _table(raw: dict[str, Any], key: str, where: str) -> dict[str, Any]:
    value = raw.pop(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{where}.{key} must be a table")
    return dict(value)


def _no_leftovers(table: dict[str, Any], where: str) -> None:
    if table:
        raise ConfigError(f"unknown key(s) in [{where}]: {', '.join(sorted(table))}")


def _positive(value: float, name: str, allow_zero: bool = False) -> None:
    if value < 0 or (value == 0 and not allow_zero):
        raise ConfigError(f"{name} must be {'>= 0' if allow_zero else '> 0'}, got {value}")


def _bcm_pin(value: int, name: str) -> None:
    if not 0 <= value <= 27:
        raise ConfigError(f"{name} must be a BCM GPIO number 0..27, got {value}")
    if value in I2C_PINS:
        raise ConfigError(f"{name}={value} is reserved for I2C (PCA9685)")


def _parse_system(t: dict[str, Any]) -> SystemConfig:
    w = "system"
    d = SystemConfig()
    cfg = SystemConfig(
        mode=_take(t, "mode", str, w, d.mode),
        dry_run=_take(t, "dry_run", bool, w, d.dry_run),
        profile=_take(t, "profile", str, w, d.profile),
        log_level=_take(t, "log_level", str, w, d.log_level).upper(),
        gpio_pin_factory=_take(t, "gpio_pin_factory", str, w, d.gpio_pin_factory),
    )
    _no_leftovers(t, w)
    if cfg.mode not in VALID_MODES:
        raise ConfigError(f"system.mode must be one of {VALID_MODES}")
    if cfg.profile not in VALID_PROFILES:
        raise ConfigError(f"system.profile must be one of {VALID_PROFILES}")
    if cfg.gpio_pin_factory not in VALID_PIN_FACTORIES:
        raise ConfigError(f"system.gpio_pin_factory must be one of {VALID_PIN_FACTORIES}")
    if cfg.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ConfigError(f"system.log_level invalid: {cfg.log_level}")
    return cfg


def _parse_pir(t: dict[str, Any]) -> PirConfig:
    w = "pir"
    d = PirConfig()
    cfg = PirConfig(
        name=_take(t, "name", str, w, d.name),
        pin=_take(t, "pin", int, w, d.pin),
        pull_down=_take(t, "pull_down", bool, w, d.pull_down),
        debounce_s=_take(t, "debounce_s", float, w, d.debounce_s),
        min_event_interval_s=_take(t, "min_event_interval_s", float, w, d.min_event_interval_s),
        warmup_s=_take(t, "warmup_s", float, w, d.warmup_s),
        stuck_active_warn_s=_take(t, "stuck_active_warn_s", float, w, d.stuck_active_warn_s),
        poll_interval_s=_take(t, "poll_interval_s", float, w, d.poll_interval_s),
    )
    _no_leftovers(t, w)
    _bcm_pin(cfg.pin, "pir.pin")
    for name in ("debounce_s", "min_event_interval_s", "warmup_s"):
        _positive(getattr(cfg, name), f"pir.{name}", allow_zero=True)
    _positive(cfg.stuck_active_warn_s, "pir.stuck_active_warn_s")
    _positive(cfg.poll_interval_s, "pir.poll_interval_s")
    return cfg


def _parse_relay(t: dict[str, Any]) -> RelayConfig:
    w = "relay"
    raw_channels = _table(t, "channels", w)
    channels: dict[str, RelayChannelConfig] = {}
    for name, ch_raw in raw_channels.items():
        cw = f"relay.channels.{name}"
        if not isinstance(ch_raw, dict):
            raise ConfigError(f"{cw} must be a table")
        ch = dict(ch_raw)
        channel = RelayChannelConfig(
            name=name,
            pin=_take(ch, "pin", int, cw),
            max_on_s=_take(ch, "max_on_s", float, cw),
            min_off_s=_take(ch, "min_off_s", float, cw, 2.0),
            validated=_take(ch, "validated", bool, cw, False),
        )
        _no_leftovers(ch, cw)
        _bcm_pin(channel.pin, f"{cw}.pin")
        _positive(channel.max_on_s, f"{cw}.max_on_s")
        _positive(channel.min_off_s, f"{cw}.min_off_s", allow_zero=True)
        channels[name] = channel
    missing = [c for c in REQUIRED_RELAY_CHANNELS if c not in channels]
    if missing:
        raise ConfigError(f"relay.channels missing: {', '.join(missing)}")
    cfg = RelayConfig(
        channels=channels,
        active_low=_take(t, "active_low", bool, w, True),
        watchdog_period_s=_take(t, "watchdog_period_s", float, w, 0.1),
        heartbeat_timeout_s=_take(t, "heartbeat_timeout_s", float, w, 2.0),
    )
    _no_leftovers(t, w)
    _positive(cfg.watchdog_period_s, "relay.watchdog_period_s")
    _positive(cfg.heartbeat_timeout_s, "relay.heartbeat_timeout_s", allow_zero=True)
    if cfg.watchdog_period_s > min(c.max_on_s for c in channels.values()):
        raise ConfigError("relay.watchdog_period_s must not exceed the smallest max_on_s")
    return cfg


def _parse_axis(t: dict[str, Any], where: str) -> ServoAxisConfig:
    cfg = ServoAxisConfig(
        channel=_take(t, "channel", int, where),
        min_angle_deg=_take(t, "min_angle_deg", float, where),
        max_angle_deg=_take(t, "max_angle_deg", float, where),
        center_angle_deg=_take(t, "center_angle_deg", float, where, 90.0),
        max_speed_dps=_take(t, "max_speed_dps", float, where, 30.0),
        deadband_deg=_take(t, "deadband_deg", float, where, 0.5),
        inverted=_take(t, "inverted", bool, where, False),
        min_pulse_us=_take(t, "min_pulse_us", int, where, 750),
        max_pulse_us=_take(t, "max_pulse_us", int, where, 2250),
        actuation_range_deg=_take(t, "actuation_range_deg", float, where, 180.0),
        validated=_take(t, "validated", bool, where, False),
    )
    _no_leftovers(t, where)
    if not 0 <= cfg.channel <= 15:
        raise ConfigError(f"{where}.channel must be 0..15")
    _positive(cfg.actuation_range_deg, f"{where}.actuation_range_deg")
    if not 0 <= cfg.min_angle_deg < cfg.max_angle_deg <= cfg.actuation_range_deg:
        raise ConfigError(f"{where}: need 0 <= min_angle_deg < max_angle_deg <= actuation_range_deg")
    if not cfg.min_angle_deg <= cfg.center_angle_deg <= cfg.max_angle_deg:
        raise ConfigError(f"{where}.center_angle_deg must lie within [min_angle_deg, max_angle_deg]")
    _positive(cfg.max_speed_dps, f"{where}.max_speed_dps")
    _positive(cfg.deadband_deg, f"{where}.deadband_deg", allow_zero=True)
    if not 0 < cfg.min_pulse_us < cfg.max_pulse_us:
        raise ConfigError(f"{where}: need 0 < min_pulse_us < max_pulse_us")
    return cfg


def _parse_servo(t: dict[str, Any]) -> ServoConfig:
    w = "servo"
    pan = _parse_axis(_table(t, "pan", w), "servo.pan")
    tilt = _parse_axis(_table(t, "tilt", w), "servo.tilt")
    cfg = ServoConfig(
        pan=pan,
        tilt=tilt,
        i2c_bus=_take(t, "i2c_bus", int, w, 1),
        address=_take(t, "address", int, w, 0x40),
        frequency_hz=_take(t, "frequency_hz", int, w, 50),
        shutdown_behavior=_take(t, "shutdown_behavior", str, w, "hold"),
        update_interval_s=_take(t, "update_interval_s", float, w, 0.02),
    )
    _no_leftovers(t, w)
    if pan.channel == tilt.channel:
        raise ConfigError("servo.pan.channel and servo.tilt.channel must differ")
    if not 0x03 <= cfg.address <= 0x77:
        raise ConfigError("servo.address must be a 7-bit I2C address")
    if not 24 <= cfg.frequency_hz <= 1526:
        raise ConfigError("servo.frequency_hz outside the PCA9685 range 24..1526")
    if cfg.shutdown_behavior not in VALID_SHUTDOWN_BEHAVIORS:
        raise ConfigError(f"servo.shutdown_behavior must be one of {VALID_SHUTDOWN_BEHAVIORS}")
    _positive(cfg.update_interval_s, "servo.update_interval_s")
    return cfg


def parse_config(raw: dict[str, Any], source: str = "<memory>") -> BeeGuardConfig:
    """Build a validated config from a parsed TOML document (dict)."""
    raw = dict(raw)
    cfg = BeeGuardConfig(
        system=_parse_system(_table(raw, "system", "")),
        pir=_parse_pir(_table(raw, "pir", "")),
        relay=_parse_relay(_table(raw, "relay", "")),
        servo=_parse_servo(_table(raw, "servo", "")),
        source=source,
    )
    _no_leftovers(raw, "<root>")

    pins = [cfg.pir.pin] + [c.pin for c in cfg.relay.channels.values()]
    if len(pins) != len(set(pins)):
        raise ConfigError(f"GPIO pins must be unique, got {pins}")

    if cfg.system.profile == "field":
        unvalidated = cfg.unvalidated_items()
        if unvalidated:
            raise ConfigError(
                "profile 'field' refused: unvalidated safety items: " + ", ".join(unvalidated)
            )
    return cfg


def load_config(path: str | Path | None = None) -> BeeGuardConfig:
    """Load and validate a TOML config file (defaults to configs/default.toml)."""
    p = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    try:
        with p.open("rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {p}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {p}: {exc}") from exc
    return parse_config(raw, source=str(p))
