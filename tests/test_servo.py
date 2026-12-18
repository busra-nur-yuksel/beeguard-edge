from __future__ import annotations

import dataclasses

import pytest

from config import ServoAxisConfig
from hardware.interfaces import HardwareError
from hardware.mock import MockServoDriver
from hardware.servo import MAX_STEP_DT_S, PanTilt, ServoAxis, ServoError

AXIS = ServoAxisConfig(
    channel=0,
    min_angle_deg=75.0,
    max_angle_deg=105.0,
    center_angle_deg=90.0,
    max_speed_dps=30.0,
    deadband_deg=0.5,
)


def make_axis(clock, cfg: ServoAxisConfig = AXIS, home: bool = True):  # type: ignore[no-untyped-def]
    driver = MockServoDriver()
    axis = ServoAxis("pan", cfg, driver, clock=clock)
    axis.open()
    if home:
        axis.home()
    return axis, driver


def run(axis, clock, seconds: float, dt: float = 0.02) -> None:  # type: ignore[no-untyped-def]
    for _ in range(int(round(seconds / dt))):
        clock.advance(dt)
        axis.update()


def all_written(driver: MockServoDriver, channel: int = 0) -> list[float]:
    return [a for ch, a in driver.history if ch == channel and a is not None]


def test_open_configures_pulse_range(clock) -> None:  # type: ignore[no-untyped-def]
    _, driver = make_axis(clock, home=False)
    assert driver.channel_config[0] == (750, 2250, 180.0)
    assert driver.history == []  # opening alone never moves the servo


def test_home_commands_center(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    assert driver.angles[0] == 90.0
    assert axis.is_settled


def test_commands_refused_before_home(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock, home=False)
    with pytest.raises(ServoError, match="not homed"):
        axis.set_target(5.0)
    with pytest.raises(ServoError, match="not homed"):
        axis.update()


@pytest.mark.parametrize("logical, expected", [(100.0, 105.0), (-100.0, 75.0), (10.0, 100.0)])
def test_targets_clamped_to_mechanical_limits(clock, logical, expected) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    assert axis.set_target(logical) == expected
    run(axis, clock, 3.0)
    assert driver.angles[0] == pytest.approx(expected)
    assert all(75.0 <= a <= 105.0 for a in all_written(driver))


def test_clamp_events_counted(clock) -> None:  # type: ignore[no-untyped-def]
    axis, _ = make_axis(clock)
    axis.set_target(50.0)
    assert axis.clamp_events == 1


def test_non_finite_target_refused(clock) -> None:  # type: ignore[no-untyped-def]
    axis, _ = make_axis(clock)
    with pytest.raises(ServoError):
        axis.set_target(float("nan"))


def test_speed_limit_respected(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    axis.set_target(15.0)
    run(axis, clock, 0.2)
    assert driver.angles[0] == pytest.approx(90.0 + 30.0 * 0.2)
    written = [90.0] + all_written(driver)[1:]
    steps = [abs(b - a) for a, b in zip(written, written[1:])]
    assert max(steps) <= 30.0 * 0.02 + 1e-9
    run(axis, clock, 1.0)
    assert driver.angles[0] == pytest.approx(105.0)
    assert axis.is_settled


def test_late_update_cannot_jump(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    axis.set_target(15.0)
    clock.advance(5.0)  # e.g. the loop stalled
    axis.update()
    assert driver.angles[0] == pytest.approx(90.0 + 30.0 * MAX_STEP_DT_S)


def test_deadband_ignores_small_target_changes(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    assert axis.set_target(0.3) == 90.0
    run(axis, clock, 0.5)
    assert all_written(driver) == [90.0]
    assert axis.set_target(0.6) == pytest.approx(90.6)


def test_inverted_axis(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock, dataclasses.replace(AXIS, inverted=True))
    assert axis.set_target(10.0) == 80.0
    run(axis, clock, 1.0)
    assert axis.current_logical == pytest.approx(10.0)
    assert axis.logical_limits == (-15.0, 15.0)


def test_driver_failure_latches_fault(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    axis.set_target(10.0)
    driver.fail_writes = True
    with pytest.raises(ServoError, match="driver failure"):
        run(axis, clock, 0.1)
    driver.fail_writes = False
    assert not axis.health().ok
    with pytest.raises(ServoError, match="fault"):
        axis.set_target(0.0)


def test_shutdown_hold_keeps_pulse_release_stops_it(clock) -> None:  # type: ignore[no-untyped-def]
    axis, driver = make_axis(clock)
    axis.shutdown("hold")
    assert driver.angles[0] == 90.0
    axis2, driver2 = make_axis(clock)
    axis2.shutdown("release")
    assert driver2.angles[0] is None


def test_unknown_shutdown_behavior_rejected(clock) -> None:  # type: ignore[no-untyped-def]
    axis, _ = make_axis(clock)
    with pytest.raises(ServoError):
        axis.shutdown("drop")


def make_pan_tilt(clock, behavior: str = "hold"):  # type: ignore[no-untyped-def]
    driver = MockServoDriver()
    pan = ServoAxis("pan", AXIS, driver, clock=clock)
    tilt = ServoAxis("tilt", dataclasses.replace(AXIS, channel=1, max_speed_dps=20.0), driver, clock=clock)
    pt = PanTilt(pan, tilt, driver, shutdown_behavior=behavior)
    pt.open()
    pt.home()
    return pt, driver


def test_pan_tilt_moves_both_axes_within_limits(clock) -> None:  # type: ignore[no-untyped-def]
    pt, driver = make_pan_tilt(clock)
    assert pt.set_target(10.0, -50.0) == (100.0, 75.0)
    for _ in range(200):
        clock.advance(0.02)
        pt.update()
    assert pt.is_settled
    assert driver.angles == {0: 100.0, 1: 75.0}
    assert pt.health().ok


def test_pan_tilt_fault_on_one_axis_blocks_both(clock) -> None:  # type: ignore[no-untyped-def]
    pt, driver = make_pan_tilt(clock)
    pt.set_target(10.0, 10.0)
    driver.fail_writes = True
    with pytest.raises(HardwareError):
        clock.advance(0.02)
        pt.update()
    driver.fail_writes = False
    with pytest.raises(ServoError, match="fault"):
        pt.set_target(0.0, 0.0)
    assert not pt.health().ok


@pytest.mark.parametrize("behavior, expected", [("hold", {0: 90.0, 1: 90.0}), ("release", {0: None, 1: None})])
def test_pan_tilt_close_applies_behavior(clock, behavior, expected) -> None:  # type: ignore[no-untyped-def]
    pt, driver = make_pan_tilt(clock, behavior)
    pt.close()
    assert driver.angles == expected
    assert driver.closed
