"""TargetTracker: association, stable selection, hysteresis, locking."""

from __future__ import annotations

import dataclasses

from config import SpeciesPolicy, TrackingConfig
from core.policy import Candidate
from vision.tracking import TargetTracker

BOAR = SpeciesPolicy("wild_boar", allowed=True, light_s=1.0, priority=2)
BEAR = SpeciesPolicy("bear", allowed=True, light_s=1.0, priority=5)
CFG = TrackingConfig()


def cand(policy: SpeciesPolicy, cx: float, cy: float = 0.5, conf: float = 0.9, size: float = 0.1) -> Candidate:
    return Candidate(policy.label, conf, (cx - size / 2, cy - size / 2, cx + size / 2, cy + size / 2), policy)


def test_association_keeps_track_ids_for_moving_target() -> None:
    tr = TargetTracker(CFG)
    ids = set()
    for i in range(10):
        sel = tr.update([cand(BOAR, 0.3 + 0.03 * i)], now=i * 0.1)
        ids.add(sel.track_id)
    assert ids == {1} and tr.selected.hits == 10


def test_jump_beyond_gate_creates_new_track() -> None:
    tr = TargetTracker(CFG)
    tr.update([cand(BOAR, 0.2)], 0.0)
    tr.update([cand(BOAR, 0.8)], 0.1)
    assert len(tr.tracks) == 2


def test_same_species_tracks_do_not_swap_identities() -> None:
    tr = TargetTracker(CFG)
    for i in range(5):
        tr.update([cand(BOAR, 0.3), cand(BOAR, 0.7)], i * 0.1)
    centers = sorted(round(t.center[0], 2) for t in tr.tracks)
    assert centers == [0.3, 0.7] and all(t.hits == 5 for t in tr.tracks)


def test_stale_tracks_expire() -> None:
    tr = TargetTracker(dataclasses.replace(CFG, max_age_s=1.0))
    tr.update([cand(BOAR, 0.5)], 0.0)
    tr.update([], 0.5)
    assert tr.selected is not None and not tr.selected.matched
    tr.update([], 1.6)
    assert tr.tracks == [] and tr.selected is None


def test_priority_dominates_initial_selection() -> None:
    tr = TargetTracker(CFG)
    sel = tr.update([cand(BOAR, 0.5, conf=0.99), cand(BEAR, 0.9, conf=0.65)], 0.0)
    assert sel.label == "bear"


def test_similar_challenger_never_causes_switch() -> None:
    tr = TargetTracker(CFG, min_hits=3)
    tr.update([cand(BOAR, 0.45)], 0.0)
    first = tr.selected.track_id
    for i in range(1, 30):  # second boar, slightly better placed, alternating confidence
        conf = 0.95 if i % 2 else 0.85
        tr.update([cand(BOAR, 0.45, conf=0.9), cand(BOAR, 0.55, conf=conf)], i * 0.1)
    assert tr.selected.track_id == first and tr.switches == 1


def test_much_better_challenger_switches_after_hold_frames() -> None:
    tr = TargetTracker(dataclasses.replace(CFG, switch_hold_frames=3), min_hits=3)
    tr.update([cand(BOAR, 0.5)], 0.0)
    boar_id = tr.selected.track_id
    seen = []
    for i in range(1, 8):
        tr.update([cand(BOAR, 0.5), cand(BEAR, 0.8)], i * 0.1)
        seen.append(tr.selected.label)
    # bear needs min_hits (3) and then 3 consecutive winning frames
    assert seen[:4] == ["wild_boar"] * 4 and seen[-1] == "bear"
    assert tr.selected.track_id != boar_id


def test_challenger_counter_resets_when_it_stops_winning() -> None:
    tr = TargetTracker(dataclasses.replace(CFG, switch_hold_frames=3), min_hits=1)
    tr.update([cand(BOAR, 0.5)], 0.0)
    pattern = [True, True, False, True, True, False, True, True]
    for i, bear_visible in enumerate(pattern, start=1):
        tr.update([cand(BOAR, 0.5)] + ([cand(BEAR, 0.8)] if bear_visible else []), i * 0.1)
    assert tr.selected.label == "wild_boar"


def test_locked_selection_never_switches() -> None:
    tr = TargetTracker(CFG, min_hits=1)
    tr.update([cand(BOAR, 0.5)], 0.0)
    tr.locked = True
    for i in range(1, 10):
        tr.update([cand(BOAR, 0.5), cand(BEAR, 0.5, cy=0.3)], i * 0.1)
    assert tr.selected.label == "wild_boar"


def test_invisible_selection_is_replaced_by_visible_track() -> None:
    tr = TargetTracker(dataclasses.replace(CFG, switch_hold_frames=2, max_age_s=5.0), min_hits=2)
    tr.update([cand(BOAR, 0.2)], 0.0)
    old = tr.selected.track_id
    for i in range(1, 5):  # same animal reappears far away (new track)
        tr.update([cand(BOAR, 0.8)], i * 0.1)
    assert tr.selected.track_id != old


def test_select_label() -> None:
    tr = TargetTracker(CFG)
    tr.update([cand(BEAR, 0.2), cand(BOAR, 0.6)], 0.0)
    assert tr.selected.label == "bear"
    assert tr.select_label("wild_boar").label == "wild_boar"
    assert tr.selected.label == "wild_boar"
    assert tr.select_label("marten") is None


def test_center_is_smoothed() -> None:
    tr = TargetTracker(dataclasses.replace(CFG, smoothing=0.5, assoc_max_dist=0.5))
    tr.update([cand(BOAR, 0.4)], 0.0)
    tr.update([cand(BOAR, 0.6)], 0.1)
    assert abs(tr.selected.center[0] - 0.5) < 1e-9
