"""Closed loop with a physical servo model (lag, slow slew), jittered FPS and
inference latency (audit Y3, O7). The camera sees the PHYSICAL pose; the
controller only knows the commanded pose."""

from __future__ import annotations

import pytest

from core.controller import State

from .helpers import BADGER, BOAR, Harness, sim_cfg
from .sim_world import Body, WorldSim


def run_until_deterrence(h: Harness, sim: WorldSim, body: Body, max_steps: int = 120, dt: float = 0.2):  # type: ignore[no-untyped-def]
    for _ in range(max_steps):
        sim.step(dt, ticks=4)
        if h.relay_low_ever():
            return sim.angular_error(body)
    return None


@pytest.mark.parametrize("real_lag, configured_lag", [(0.25, 0.0), (0.25, 0.25), (0.5, 0.0), (0.5, 0.5)])
def test_deterrence_only_when_physically_aimed(clock, real_lag, configured_lag) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(aiming={"servo_lag_s": configured_lag}))
    sim = WorldSim(h, servo_lag_s=real_lag, servo_speed_dps=20.0, fps_jitter=0.3, latency_s=0.2, seed=1)
    boar = sim.add(Body(BOAR, az=12.0, el=-6.0))
    h.motion()
    err = run_until_deterrence(h, sim, boar)
    assert err is not None, "never deterred"
    assert err < h.cfg.aiming.on_target_deg  # the PHYSICAL platform points at the animal
    assert sim.pan_reversals <= 2  # no oscillation


def test_lag_compensation_improves_final_aim(clock) -> None:  # type: ignore[no-untyped-def]
    errors = {}
    for configured in (0.0, 0.5):
        from .conftest import FakeClock

        c = FakeClock()
        h = Harness(c, sim_cfg(aiming={"servo_lag_s": configured}))
        sim = WorldSim(h, servo_lag_s=0.5, servo_speed_dps=20.0, latency_s=0.2, seed=2)
        boar = sim.add(Body(BOAR, az=12.0, el=-6.0))
        h.motion()
        errors[configured] = run_until_deterrence(h, sim, boar)
    assert errors[0.5] is not None and errors[0.0] is not None
    assert errors[0.5] <= errors[0.0]


@pytest.mark.parametrize("fps", [2.0, 3.0, 5.0])
def test_low_and_jittered_fps_keep_one_track(clock, fps) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}))
    sim = WorldSim(h, servo_lag_s=0.2, servo_speed_dps=25.0, fps_jitter=0.4, latency_s=0.15, seed=4)
    sim.add(Body(BOAR, az=14.0, el=-10.0))
    h.motion()
    for _ in range(int(8 * fps)):
        sim.step(1.0 / fps, ticks=max(1, int(round(0.25 / fps * 20))))
    assert h.ctrl.state is State.TRACKING
    assert h.ctrl.tracker._next_id - 1 == 1  # motion compensation: the track never broke  # noqa: SLF001
    assert h.rec.of_type("target_aimed")


def test_label_flicker_does_not_stop_deterrence(clock) -> None:  # type: ignore[no-untyped-def]
    """O7: the same animal alternately classified as badger / boar keeps its track."""
    h = Harness(clock)
    sim = WorldSim(h)
    animal = sim.add(Body(BOAR, az=0.0, el=0.0))
    h.motion()
    sim.run(1.0)
    assert h.ctrl.state is State.DETERRENCE
    for i in range(10):  # 1 s of flicker, shorter than the 4 s light time
        animal.label = BADGER if i % 2 else BOAR
        sim.step()
    assert h.ctrl.state is State.DETERRENCE
    assert not h.rec.of_type("target_lost")
