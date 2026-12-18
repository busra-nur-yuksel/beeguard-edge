"""Backend selection, mock isolation, safe open/close and real-adapter contracts."""

from __future__ import annotations

import subprocess
import sys
import types

import pytest

from config import parse_config
from hardware import factory, real
from hardware.factory import build_hardware
from hardware.interfaces import HardwareError
from hardware.mock import MockDigitalInput, MockDigitalOutput, MockServoDriver

from .conftest import ROOT, default_raw


def test_default_config_builds_only_mocks(cfg) -> None:  # type: ignore[no-untyped-def]
    hw = build_hardware(cfg)
    assert set(hw.backends.values()) == {"mock"}
    assert hw.actuators_live is False


def test_mock_mode_does_not_import_hardware_libraries() -> None:
    code = (
        "import sys; sys.path.insert(0, r'%s');"
        "from config import load_config; from hardware.factory import build_hardware;"
        "hw = build_hardware(load_config()); hw.open(); hw.close();"
        "bad = [m for m in ('gpiozero', 'lgpio', 'adafruit_servokit', 'board', 'busio') if m in sys.modules];"
        "print(bad); sys.exit(1 if bad else 0)" % ROOT
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_hardware_open_close_lifecycle(cfg) -> None:  # type: ignore[no-untyped-def]
    hw = build_hardware(cfg)
    with hw:
        health = hw.health()
        assert health["relays"].ok and health["pir"].ok and health["pan_tilt"].ok
        hw.projector.activate(1.0)
        assert hw.relays.is_on("light")
    outputs = hw.relays._outputs  # noqa: SLF001 - test inspection
    assert all(o.level is True and o.closed for o in outputs.values())


def test_open_failure_leaves_relays_off(cfg, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    hw = build_hardware(cfg)
    monkeypatch.setattr(hw.pan_tilt, "open", lambda: (_ for _ in ()).throw(HardwareError("I2C gone")))
    with pytest.raises(HardwareError):
        hw.open()
    outputs = hw.relays._outputs  # noqa: SLF001
    assert all(o.level is True for o in outputs.values())
    assert not hw.relays.health().ok


def _real_cfg(dry_run: bool):  # type: ignore[no-untyped-def]
    raw = default_raw()
    raw["system"]["mode"] = "real"
    raw["system"]["dry_run"] = dry_run
    return parse_config(raw)


def _patch_real(monkeypatch, fail_servo: bool = False) -> dict[str, list]:  # type: ignore[no-untyped-def]
    made: dict[str, list] = {"inputs": [], "outputs": []}

    def fake_input(pin, pull_down, pin_factory=None):  # type: ignore[no-untyped-def]
        obj = MockDigitalInput(pin)
        made["inputs"].append(obj)
        return obj

    def fake_output(pin, initial_level, pin_factory=None):  # type: ignore[no-untyped-def]
        obj = MockDigitalOutput(pin, initial_level)
        made["outputs"].append(obj)
        return obj

    def fake_servo(address, frequency_hz, i2c_bus=1):  # type: ignore[no-untyped-def]
        if fail_servo:
            raise HardwareError("PCA9685 not reachable")
        return MockServoDriver()

    monkeypatch.setattr(real, "make_pin_factory", lambda name: None)
    monkeypatch.setattr(real, "GpioZeroInput", fake_input)
    monkeypatch.setattr(real, "GpioZeroOutput", fake_output)
    monkeypatch.setattr(real, "Pca9685ServoDriver", fake_servo)
    return made


def test_real_dry_run_reads_pir_but_never_drives_actuators(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    made = _patch_real(monkeypatch)
    hw = build_hardware(_real_cfg(dry_run=True))
    assert hw.backends == {
        "pir": "gpiozero",
        "relay.light": "mock",
        "relay.siren": "mock",
        "servo": "mock",
    }
    assert len(made["inputs"]) == 1 and made["outputs"] == []


def test_real_live_claims_relays_at_off_level(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    made = _patch_real(monkeypatch)
    hw = build_hardware(_real_cfg(dry_run=False))
    assert hw.actuators_live
    assert [o.pin for o in made["outputs"]] == [17, 22]
    assert all(o.history == [True] for o in made["outputs"])  # claimed HIGH = OFF


def test_partial_build_failure_releases_claimed_pins(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    made = _patch_real(monkeypatch, fail_servo=True)
    with pytest.raises(HardwareError):
        build_hardware(_real_cfg(dry_run=False))
    assert all(o.closed and o.level is True for o in made["outputs"])
    assert all(i.closed for i in made["inputs"])


# ---- real adapters against fake libraries ------------------------------------


def test_real_backends_report_missing_libraries(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setitem(sys.modules, "gpiozero", None)
    monkeypatch.setitem(sys.modules, "adafruit_servokit", None)
    with pytest.raises(HardwareError, match="gpiozero"):
        real.GpioZeroOutput(17, True)
    with pytest.raises(HardwareError, match="gpiozero"):
        real.GpioZeroInput(27, True)
    with pytest.raises(HardwareError, match="servokit"):
        real.Pca9685ServoDriver(0x40, 50)


def test_gpiozero_output_claims_pin_in_electrical_terms(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls: dict[str, object] = {}

    class FakeDevice:
        def __init__(self, pin, active_high, initial_value, pin_factory=None):  # type: ignore[no-untyped-def]
            calls.update(pin=pin, active_high=active_high, initial_value=initial_value)
            self.value = initial_value

        def on(self) -> None:
            self.value = True

        def off(self) -> None:
            self.value = False

        def close(self) -> None:
            calls["closed"] = True

    monkeypatch.setitem(sys.modules, "gpiozero", types.SimpleNamespace(DigitalOutputDevice=FakeDevice))
    out = real.GpioZeroOutput(17, initial_level=True)
    assert calls == {"pin": 17, "active_high": True, "initial_value": True}
    out.write(False)
    assert out._dev.value is False  # noqa: SLF001
    out.close()
    assert calls["closed"] is True


def test_pca9685_close_does_not_reset_chip(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    class FakeServo:
        angle: float | None = None

        def set_pulse_width_range(self, lo: int, hi: int) -> None:
            self.range = (lo, hi)

    class FakeKit:
        def __init__(self, channels, address, frequency):  # type: ignore[no-untyped-def]
            self.servo = [FakeServo() for _ in range(channels)]
            self.deinit_called = False
            self._pca = types.SimpleNamespace(deinit=self._deinit)

        def _deinit(self) -> None:
            self.deinit_called = True

    monkeypatch.setitem(sys.modules, "adafruit_servokit", types.SimpleNamespace(ServoKit=FakeKit))
    drv = real.Pca9685ServoDriver(0x40, 50)
    kit = drv._kit  # noqa: SLF001
    drv.configure_channel(0, 750, 2250, 180.0)
    drv.set_angle(0, 90.0)
    assert kit.servo[0].angle == 90.0
    drv.release(0)
    assert kit.servo[0].angle is None
    drv.close()
    assert kit.deinit_called is False


def test_pca9685_rejects_other_buses() -> None:
    with pytest.raises(HardwareError, match="bus 1"):
        real.Pca9685ServoDriver(0x40, 50, i2c_bus=0)


def test_factory_module_import_has_no_side_effects() -> None:
    assert factory.build_hardware is build_hardware
