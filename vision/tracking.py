"""Multi-target tracking and stable target selection.

Detections of deterrence-target species ("candidates") are associated
frame-to-frame by label and center distance (normalized image units). One
track is *selected* as the target:

* score = w_priority * species priority + w_confidence * confidence
          + w_area * box area - w_center * distance to the aim point
* a challenger replaces the selected track only if its score is higher by
  ``switch_margin`` on ``switch_hold_frames`` consecutive frames and it has
  been seen at least ``min_hits`` times (no ping-pong between animals);
* if the selected track stays unmatched for ``switch_hold_frames`` frames,
  the best visible track is taken over;
* while ``locked`` (during deterrence) the selection never changes.

Association is by position (``cross_label``): the same animal may flicker
between labels (e.g. marten/badger); the track label is the
confidence-weighted majority vote. Before associating, track centers are
shifted by the platform motion between the two frames (``shift``), so a
turning camera does not break tracks at low frame rates.

Coordinates are image coordinates; because the camera moves with the
pan-tilt platform they are only compared between consecutive frames.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from config import SpeciesPolicy, TrackingConfig
from core.policy import Candidate


@dataclass
class Track:
    track_id: int
    label: str
    policy: SpeciesPolicy
    confidence: float
    bbox: tuple[float, float, float, float]
    center: tuple[float, float]  # smoothed
    first_seen: float
    last_seen: float
    hits: int = 1
    misses: int = 0  # consecutive updates without a match
    matched: bool = True  # matched in the latest update
    votes: dict[str, float] = field(default_factory=dict)
    policies: dict[str, SpeciesPolicy] = field(default_factory=dict)

    @property
    def area(self) -> float:
        x1, y1, x2, y2 = self.bbox
        return max(0.0, x2 - x1) * max(0.0, y2 - y1)

    def as_candidate(self) -> Candidate:
        return Candidate(self.label, self.confidence, self.bbox, self.policy)


def _center(bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    return ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)


class TargetTracker:
    def __init__(
        self,
        cfg: TrackingConfig,
        *,
        aim_point: tuple[float, float] = (0.5, 0.5),
        min_hits: int = 1,
    ) -> None:
        self._cfg = cfg
        self._aim = aim_point
        self._min_hits = min_hits
        self._tracks: dict[int, Track] = {}
        self._next_id = 1
        self._selected: int | None = None
        self._challenger: int | None = None
        self._challenger_frames = 0
        self.locked = False
        self.switches = 0

    # ---- queries ------------------------------------------------------------

    @property
    def tracks(self) -> list[Track]:
        return list(self._tracks.values())

    @property
    def selected(self) -> Track | None:
        return None if self._selected is None else self._tracks.get(self._selected)

    def score(self, t: Track) -> float:
        c = self._cfg
        dist = math.dist(t.center, self._aim)
        return (
            c.weight_priority * t.policy.priority
            + c.weight_confidence * t.confidence
            + c.weight_area * t.area
            - c.weight_center * dist
        )

    # ---- commands -----------------------------------------------------------

    def reset(self) -> None:
        self._tracks.clear()
        self._selected = None
        self._challenger = None
        self._challenger_frames = 0
        self.locked = False

    def select(self, track_id: int) -> None:
        if track_id not in self._tracks:
            raise KeyError(track_id)
        if track_id != self._selected:
            self._selected = track_id
            self.switches += 1
        self._challenger, self._challenger_frames = None, 0

    def select_label(self, label: str) -> Track | None:
        """Select the best-scoring track of ``label`` (used when a species is confirmed)."""
        options = [t for t in self._tracks.values() if t.label == label]
        if not options:
            return None
        current = self.selected
        if current is not None and current.label == label:
            return current
        best = max(options, key=self.score)
        self.select(best.track_id)
        return best

    def update(
        self,
        candidates: Sequence[Candidate],
        now: float,
        shift: tuple[float, float] = (0.0, 0.0),
    ) -> Track | None:
        """Associate one frame of candidates; returns the selected track.

        ``shift`` is the expected image displacement caused by the platform
        motion since the previous frame (normalized units).
        """
        use_shift = self._cfg.motion_compensation and shift != (0.0, 0.0)
        for t in self._tracks.values():
            t.matched = False
            t.misses += 1
            if use_shift:
                t.center = (t.center[0] + shift[0], t.center[1] + shift[1])
        unmatched = list(candidates)
        # Greedy nearest-neighbour association, most recently seen tracks first.
        for t in sorted(self._tracks.values(), key=lambda tr: tr.last_seen, reverse=True):
            best_i, best_d = None, self._cfg.assoc_max_dist
            for i, c in enumerate(unmatched):
                if c.label != t.label and not self._cfg.cross_label:
                    continue
                d = math.dist(_center(c.bbox), t.center)
                if d <= best_d:
                    best_i, best_d = i, d
            if best_i is not None:
                self._absorb(t, unmatched.pop(best_i), now)
        for c in unmatched:
            tid = self._next_id
            self._next_id += 1
            self._tracks[tid] = Track(
                tid, c.label, c.policy, c.confidence, c.bbox, _center(c.bbox), now, now,
                votes={c.label: c.confidence}, policies={c.label: c.policy},
            )
        for tid in [tid for tid, t in self._tracks.items() if now - t.last_seen > self._cfg.max_age_s]:
            del self._tracks[tid]
        self._update_selection()
        return self.selected

    # ---- internals ----------------------------------------------------------

    def _absorb(self, t: Track, c: Candidate, now: float) -> None:
        a = self._cfg.smoothing
        cx, cy = _center(c.bbox)
        t.center = (a * cx + (1 - a) * t.center[0], a * cy + (1 - a) * t.center[1])
        t.bbox = c.bbox
        t.confidence = c.confidence
        t.last_seen = now
        for label in t.votes:  # older evidence fades
            t.votes[label] *= 0.8
        t.votes[c.label] = t.votes.get(c.label, 0.0) + c.confidence
        t.policies[c.label] = c.policy
        t.label = max(t.votes, key=t.votes.__getitem__)
        t.policy = t.policies[t.label]
        t.hits += 1
        t.misses = 0
        t.matched = True

    def _update_selection(self) -> None:
        current = self.selected
        if current is None:
            self._selected = None
            if not self.locked and self._tracks:
                best = max(self._tracks.values(), key=self.score)
                self.select(best.track_id)
            return
        if self.locked:
            return
        others = [t for t in self._tracks.values()
                  if t.track_id != current.track_id and t.matched and t.hits >= self._min_hits]
        if not others:
            self._challenger, self._challenger_frames = None, 0
            return
        challenger = max(others, key=self.score)
        if current.misses >= self._cfg.switch_hold_frames:
            # The selected animal has been invisible for several frames: take the
            # best visible one instead of waiting for the old track to expire.
            self.select(challenger.track_id)
            return
        cur_score = self.score(current)
        if self.score(challenger) > cur_score + self._cfg.switch_margin * abs(cur_score):
            if challenger.track_id == self._challenger:
                self._challenger_frames += 1
            else:
                self._challenger, self._challenger_frames = challenger.track_id, 1
            if self._challenger_frames >= self._cfg.switch_hold_frames:
                self.select(challenger.track_id)
        else:
            self._challenger, self._challenger_frames = None, 0
