"""Camera geometry, pose history, aim controller and search planner."""

from __future__ import annotations

import dataclasses
import math

import pytest

from config import AimingConfig, SearchConfig, ServoAxisConfig
from core.aiming import AimController, CameraGeometry, PoseHistory, SearchPlanner
from hardware.mock import MockServoDriver
from hardware.servo import PanTilt, ServoAxis

AIM = AimingConfig()
AXIS = ServoAxisConfig(channel=0, min_angle_deg=75.0, max_angle_deg=105.0, max_speed_dps=30.0)


def make_pan_tilt(clock):  # type: ignore[no-untyped-def]
    driver = MockServoDriver()
    pt = PanTilt(
        ServoAxis("pan", AXIS, driver, clock=clock),
        ServoAxis("tilt", dataclasses.replace(AXIS, channel=1), driver, clock=clock),
        driver,
    )
    pt.open()
    pt.home()
    return pt


def logical_targets(pt: PanTilt) -> tuple[float, float]:
    return (pt.pan.to_logical(pt.pan.target_physical), pt.tilt.to_logical(pt.tilt.target_physical))


# ---- geometry --------------------------------------------------------------------------


def test_center_has_no_error() -> None:
    assert CameraGeometry(AIM).angle_error(0.5, 0.5) == (0.0, 0.0)


def test_image_edge_is_half_fov() -> None:
    ex, ey = CameraGeometry(AIM).angle_error(1.0, 0.0)  # right edge, top edge
    assert ex == pytest.approx(AIM.hfov_deg / 2) and ey == pytest.approx(AIM.vfov_deg / 2)


def test_signs_flip_the_correction() -> None:
    geo = CameraGeometry(dataclasses.replace(AIM, pan_sign=-1, tilt_sign=-1))
    ex, ey = geo.angle_error(0.75, 0.25)
    assert ex < 0 and ey < 0


def test_boresight_offset() -> None:
    geo = CameraGeometry(dataclasses.replace(AIM, aim_x=0.6, aim_y=0.4))
    assert geo.angle_error(0.6, 0.4) == pytest.approx((0.0, 0.0))
    assert geo.angle_error(0.5, 0.5)[0] < 0


def test_pinhole_is_not_linear() -> None:
    geo = CameraGeometry(AIM)
    quarter = geo.angle_error(0.75, 0.5)[0]
    k = 2 * math.tan(math.radians(AIM.hfov_deg / 2))
    assert quarter == pytest.approx(math.degrees(math.atan(0.25 * k)))
    assert quarter > AIM.hfov_deg / 4  # wider than the linear estimate


# ---- pose history --------------------------------------------------------------------------


def test_pose_history_lookup() -> None:
    h = PoseHistory()
    for t, p in ((1.0, 0.0), (2.0, 5.0), (3.0, 10.0)):
        h.record(t, p, -p)
    assert h.at(0.5) is None
    assert h.at(2.0) == (5.0, -5.0)
    assert h.at(2.9) == (5.0, -5.0)
    assert h.at(9.0) == (10.0, -10.0)


# ---- aim controller --------------------------------------------------------------------------


def test_proportional_step_with_latency_compensation(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(AIM, pt)
    u = 0.5 + math.tan(math.radians(8.0)) / (2 * math.tan(math.radians(AIM.hfov_deg / 2)))
    status = aim.update((u, 0.5), captured_at=0.0, pose=(2.0, 0.0), now=0.1)
    assert status.error_deg[0] == pytest.approx(8.0)
    assert status.target_abs_deg[0] == pytest.approx(10.0)  # pose at capture + error
    # gain 0.6 relative to the pose at capture; within max_step of the current command (0)
    assert logical_targets(pt)[0] == pytest.approx(5.0)  # 2 + 0.6*8 = 6.8 -> limited to 0 + 5
    assert status.moving and not status.aimed


def test_deadband_and_resume_hysteresis(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(AIM, pt)
    geo_u = lambda deg: 0.5 + math.tan(math.radians(deg)) / (2 * math.tan(math.radians(AIM.hfov_deg / 2)))  # noqa: E731
    # holding initially: 1.8 deg < resume 2.0 -> no motion
    assert not aim.update((geo_u(1.8), 0.5), 0.0, (0.0, 0.0), 0.0).moving
    # 2.5 deg > resume -> starts moving
    assert aim.update((geo_u(2.5), 0.5), 0.0, (0.0, 0.0), 0.0).moving
    # while moving, keep going down to the deadband (1.0)
    assert aim.update((geo_u(1.5), 0.5), 0.0, (0.0, 0.0), 0.0).moving
    assert not aim.update((geo_u(0.8), 0.5), 0.0, (0.0, 0.0), 0.0).moving
    # holding again: 1.8 deg is ignored (no jitter-driven motion)
    assert not aim.update((geo_u(1.8), 0.5), 0.0, (0.0, 0.0), 0.0).moving


def test_aimed_after_consecutive_on_target_frames(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(AIM, pt)
    results = [aim.update((0.5, 0.5), 0.0, (0.0, 0.0), 0.0).aimed for _ in range(3)]
    assert results == [False, False, True]
    aim.update((0.9, 0.5), 0.0, (0.0, 0.0), 1.0)
    assert not aim.aimed and aim.off_target_for(1.5) == pytest.approx(0.5)
    aim.reset()
    assert not aim.aimed and aim.last is None


def test_commands_stay_within_mechanical_limits(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(AIM, pt)
    for _ in range(20):  # target at the right image edge, 31 deg away: beyond +15 deg
        status = aim.update((1.0, 0.5), 0.0, (logical_targets(pt)[0], 0.0), 0.0)
    assert logical_targets(pt)[0] == pytest.approx(15.0)
    assert status.out_of_reach


def test_disabled_aiming_never_moves_but_reports_error(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(dataclasses.replace(AIM, enabled=False), pt)
    status = aim.update((0.9, 0.5), 0.0, (0.0, 0.0), 0.0)
    assert status.error_deg[0] > 10 and logical_targets(pt) == (0.0, 0.0)


def test_hold_and_home(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(AIM, pt)
    pt.set_target(10.0, 5.0)
    for _ in range(5):
        clock.advance(0.05)
        pt.update()
    aim.hold()
    assert logical_targets(pt) == pytest.approx((pt.pan.current_logical, pt.tilt.current_logical))
    aim.home()
    assert logical_targets(pt) == (0.0, 0.0)


def test_target_velocity(clock) -> None:  # type: ignore[no-untyped-def]
    pt = make_pan_tilt(clock)
    aim = AimController(dataclasses.replace(AIM, enabled=False), pt)
    k = 2 * math.tan(math.radians(AIM.hfov_deg / 2))
    for i in range(5):  # target moves 2 deg/s to the right
        u = 0.5 + math.tan(math.radians(0.2 * i)) / k
        aim.update((u, 0.5), captured_at=i * 0.1, pose=(0.0, 0.0), now=i * 0.1)
    assert aim.target_velocity() == pytest.approx((2.0, 0.0), abs=0.05)


# ---- search planner ----------------------------------------------------------------------------


def test_search_holds_then_follows_and_is_bounded() -> None:
    s = SearchPlanner(SearchConfig(hold_s=1.0, max_offset_deg=10.0, speed_dps=10.0, timeout_s=6.0))
    s.start((5.0, 0.0), (30.0, 0.0), now=0.0)  # fast target: speed limited to 10 deg/s
    assert s.target(0.5) == (5.0, 0.0)
    assert s.target(1.5) == pytest.approx((10.0, 0.0))
    assert s.target(5.0) == pytest.approx((15.0, 0.0))  # max_offset 10 from the origin
    assert s.target(6.5) is None and not s.active


def test_search_disabled_or_stopped() -> None:
    s = SearchPlanner(SearchConfig(enabled=False))
    s.start((0.0, 0.0), (1.0, 0.0), 0.0)
    assert not s.active and s.target(0.1) is None
    s2 = SearchPlanner(SearchConfig())
    s2.start((0.0, 0.0), (0.0, 0.0), 0.0)
    s2.stop()
    assert s2.target(0.1) is None
