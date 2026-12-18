"""O2: welfare limits (hourly cap, cooldown) survive restarts."""

from __future__ import annotations

import json

from core.persist import FileStateStore, MemoryStateStore
from core.policy import Candidate, DeterrencePolicy

from .helpers import BOAR, Harness, sim_cfg


class Wall:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def target(cfg):  # type: ignore[no-untyped-def]
    return Candidate(BOAR, 0.9, (0, 0, 1, 1), cfg.deterrence.species[BOAR])


def test_hourly_limit_survives_restart(tmp_path, clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(deterrence={"max_activations_per_hour": 2})
    wall = Wall()
    store = FileStateStore(tmp_path / "state.json")
    p1 = DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=store)
    p1.record_activation()
    p1.record_activation()
    assert not p1.decide(target(cfg)).allowed
    # "restart": new process, new monotonic clock, same file
    p2 = DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=FileStateStore(tmp_path / "state.json"))
    assert "hourly" in p2.decide(target(cfg)).reason
    wall.t += 3601
    p3 = DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=FileStateStore(tmp_path / "state.json"))
    assert p3.decide(target(cfg)).allowed


def test_cooldown_survives_restart_but_is_capped(tmp_path, clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(controller={"cooldown_s": 30.0})
    wall = Wall()
    store = FileStateStore(tmp_path / "state.json")
    DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=store).note_cooldown(30.0)
    wall.t += 10
    p = DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=FileStateStore(tmp_path / "state.json"))
    assert "carried over" in p.decide(target(cfg)).reason
    wall.t += 21
    assert p.decide(target(cfg)).allowed


def test_future_timestamps_are_treated_conservatively(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(deterrence={"max_activations_per_hour": 1}, controller={"cooldown_s": 30.0})
    wall = Wall()
    store = MemoryStateStore({"activations_wall": [wall.t + 86400 * 365], "cooldown_until_wall": wall.t + 99999})
    p = DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=store)
    assert not p.decide(target(cfg)).allowed  # future activation counted as "now"
    wall.t += 31  # cooldown capped at cooldown_s from startup
    assert "hourly" in p.decide(target(cfg)).reason


def test_corrupt_state_file_means_cooldown(tmp_path, clock) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    cfg = sim_cfg(controller={"cooldown_s": 30.0})
    wall = Wall()
    p = DeterrencePolicy(cfg, clock=clock, wall_clock=wall, store=FileStateStore(path))
    assert "carried over" in p.decide(target(cfg)).reason
    wall.t += 31
    assert p.decide(target(cfg)).allowed


def test_state_file_written_atomically(tmp_path, clock) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "sub" / "state.json"
    p = DeterrencePolicy(sim_cfg(), clock=clock, wall_clock=Wall(), store=FileStateStore(path))
    p.record_activation()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["activations_wall"]) == 1
    assert not (tmp_path / "sub" / "state.json.tmp").exists()


def test_controller_persists_cooldown(clock) -> None:  # type: ignore[no-untyped-def]
    store = MemoryStateStore()
    from core.controller import Controller

    h = Harness(clock, start=False)
    h.ctrl = Controller(h.cfg, h.hw, h.vision, h.rec, clock=clock, state_store=store)
    h.ctrl.start()
    h.to_deterrence()
    assert len(store.state["activations_wall"]) == 1
    h.frames(*[], n=1)
    h.tick(0.5, n=4)  # target lost -> COOLDOWN
    assert "cooldown_until_wall" in store.state
