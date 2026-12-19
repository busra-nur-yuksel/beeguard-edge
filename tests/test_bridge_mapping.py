"""Stage 5A: controller events -> backend device API contract (pure mapping)."""

from __future__ import annotations

import json

from bridge.mapping import EventMapper, resolve_times
from bridge.timebase import Stamp, TimeBase, iso

from .helpers import BOAR, HUMAN, Harness, det, sim_cfg

BOOT = "boot-a"


def jsonl(h: Harness, synced: bool | None = True) -> list[dict]:  # type: ignore[type-arg]
    """The controller's events exactly as the JSONL file would contain them."""
    return [json.loads(e.to_json(synced)) for e in h.rec.events]


def map_all(h: Harness, cfg=None, synced: bool | None = True):  # type: ignore[no-untyped-def]
    mapper = EventMapper(cfg or h.cfg)
    ops = []
    for e in jsonl(h, synced):
        ops.extend(mapper.map(e))
    return mapper, ops


class Clock:
    def __init__(self, mono: float = 100.0, wall: float = 1_800_000_000.0) -> None:
        self.mono, self.wall = mono, wall


def timebase(clock: Clock, synced: bool | None = True, boot: str = BOOT, assume: bool = False) -> TimeBase:
    return TimeBase(boot, synced=lambda: synced, assume_synced_if_unknown=assume,
                    mono=lambda: clock.mono, wall=lambda: clock.wall)


# ---- timebase -------------------------------------------------------------------------------------


def test_same_boot_uses_monotonic_offset_even_if_recorded_unsynced() -> None:
    c = Clock()
    tb = timebase(c)
    status, value = tb.resolve(Stamp(BOOT, 40.0, "1970-01-01T00:00:00Z", False))
    assert status == "ok" and value == iso(c.wall - 60.0)


def test_same_boot_waits_for_ntp() -> None:
    tb = timebase(Clock(), synced=False)
    assert tb.resolve(Stamp(BOOT, 40.0, "2001-01-01T00:00:00Z", False)) == ("pending", None)


def test_other_boot_uses_recorded_wall_only_if_it_was_synced() -> None:
    tb = timebase(Clock())
    assert tb.resolve(Stamp("old", 5.0, "2026-12-19T08:00:00.000Z", True)) == ("ok", "2026-12-19T08:00:00.000Z")
    assert tb.resolve(Stamp("old", 5.0, "2026-12-19T08:00:00.000Z", False)) == ("unresolvable", None)


def test_unknown_sync_state_only_trusted_when_configured() -> None:
    c = Clock()
    assert timebase(c, synced=None).resolve(Stamp(BOOT, 90.0))[0] == "pending"
    assert timebase(c, synced=None, assume=True).resolve(Stamp(BOOT, 90.0))[0] == "ok"


# ---- threat lifecycle ------------------------------------------------------------------------------


def test_confirmed_deterred_and_lost_animal_maps_to_create_update_resolve(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.frames(n=10)
    mapper, ops = map_all(h)
    kinds = [(o.kind, o.op) for o in ops]
    assert kinds[0] == ("threat", "create")
    assert all(k == ("threat", "update") for k in kinds[1:])
    eid = ops[0].external_id
    assert {o.external_id for o in ops} == {eid}
    create = ops[0].payload
    assert create["externalEventId"] == eid and create["animalClass"] == BOAR
    assert "modelClassId" not in create  # mock detector: no model class table
    deter = next(o.payload for o in ops if o.payload.get("deterrenceApplied"))
    assert deter["deterrenceMethod"] == "light_sound" and deter["deterrenceResult"] == "applied"
    final = ops[-1].payload
    assert final["status"] == "resolved" and final["deterrenceResult"] == "no_longer_visible"


def test_model_class_id_comes_from_the_verified_class_table(clock) -> None:  # type: ignore[no-untyped-def]
    from config import PROJECT_ROOT, load_config

    cfg = load_config(PROJECT_ROOT / "configs/wildlife.toml")
    m = EventMapper(cfg)
    assert [m.model_class_id(x) for x in ("badger", "bear", "wild_boar", "hedgehog", "marten")] == [0, 1, 2, 3, 4]
    assert m.model_class_id("fox") is None


def test_pir_motion_and_denials_are_never_sent(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.motion()
    h.frames(det(BOAR, 0.5), n=30)  # below min_confidence: nothing confirmed
    mapper, ops = map_all(h)
    assert ops == [] and mapper.ignored > 0


def test_status_updates_are_throttled(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}, controller={"max_tracking_s": 40.0}))
    h.to_tracking()
    h.frames(det(BOAR), n=150, dt=0.2)  # 30 s of tracking, status every 1 s
    _, ops = map_all(h)
    updates = [o for o in ops if o.op == "update" and "status" not in o.payload]
    assert 2 <= len(updates) <= 4  # every update_interval_s (10 s), not every second


def test_human_events_carry_no_position_image_or_count(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock, sim_cfg(deterrence={"enabled": False}, controller={"detecting_timeout_s": 20.0}))
    h.motion()
    h.frames(det(HUMAN, 0.9), n=3)
    h.frames(n=30)
    _, ops = map_all(h)
    assert [(o.kind, o.op) for o in ops] == [("human", "create"), ("human", "update")]
    assert set(ops[0].payload) == {"externalEventId", "detectedAt", "confidence", "duringDeterrence"}
    assert set(ops[1].payload) == {"endedAt"}


def test_human_notification_off_sends_nothing(clock) -> None:  # type: ignore[no-untyped-def]
    cfg = sim_cfg(human_safety={"notify": False})
    h = Harness(clock, cfg)
    h.motion()
    h.frames(det(HUMAN, 0.9), n=3)
    _, ops = map_all(h, cfg)
    assert ops == []


def test_resolving_all_times_of_a_payload(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    h.to_deterrence()
    h.frames(n=10)
    _, ops = map_all(h, synced=True)
    tb = TimeBase("unknown-boot", synced=lambda: False)  # other boot: use recorded synced walls
    payload, status = resolve_times(ops[-1].payload, tb.resolve)
    assert status == "ok" and payload["resolvedAt"].endswith("Z") and payload["lastSeenAt"].endswith("Z")
    _, ops_unsynced = map_all(h, synced=False)
    assert resolve_times(ops_unsynced[0].payload, tb.resolve)[1] == "unresolvable"
