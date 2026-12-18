"""Detection assessment, multi-frame target confirmation and the deterrence
permission policy. Pure logic: no hardware, no threads, no I/O.

Rules (all must hold before any deterrence):

* A human at ``human_min_confidence`` or above blocks deterrence.
* An unmapped (unknown) label, or a species with ``allowed = false``, at
  ``unknown_block_confidence`` or above blocks deterrence.
* A target species must reach its own ``min_confidence``; weaker
  detections are ignored (no deterrence on low confidence).
* A target must be confirmed over ``confirm_frames`` results (never a
  single frame).
* ``deterrence.enabled`` must be true and the hourly activation cap must
  not be reached.
* On real (live) actuators every hardware and policy item must be
  validated, human detection must be validated and aiming must be
  calibrated. Otherwise only mock/dry-run actuation is possible.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from config import BeeGuardConfig, SpeciesPolicy, VisionConfig
from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.types import Detection, VisionResult


@dataclass(frozen=True)
class Candidate:
    label: str
    confidence: float
    bbox: tuple[float, float, float, float]
    policy: SpeciesPolicy


@dataclass(frozen=True)
class FrameAssessment:
    block_reason: str | None
    """e.g. 'human:person', 'unknown:cat', 'protected:hedgehog'; None = not blocked."""
    candidates: tuple[Candidate, ...]
    """Qualifying target detections, best first (priority, then confidence)."""

    @property
    def blocked(self) -> bool:
        return self.block_reason is not None

    @property
    def best(self) -> Candidate | None:
        return self.candidates[0] if self.candidates else None

    def best_of(self, label: str) -> Candidate | None:
        return next((c for c in self.candidates if c.label == label), None)


def assess_result(
    result: VisionResult, vision: VisionConfig, species: dict[str, SpeciesPolicy]
) -> FrameAssessment:
    """Classify the detections of one (ok) result."""
    humans = set(vision.human_labels)
    block: str | None = None
    candidates: list[Candidate] = []
    for d in result.detections:
        reason = _block_reason(d, humans, vision, species)
        if reason is not None:
            # Human always wins as the reported reason.
            if block is None or reason.startswith("human:"):
                block = reason
            continue
        policy = species.get(d.label)
        if policy is not None and policy.allowed and d.confidence >= policy.min_confidence:
            candidates.append(Candidate(d.label, d.confidence, d.bbox, policy))
    candidates.sort(key=lambda c: (c.policy.priority, c.confidence), reverse=True)
    return FrameAssessment(block, tuple(candidates))


def _block_reason(
    d: Detection, humans: set[str], vision: VisionConfig, species: dict[str, SpeciesPolicy]
) -> str | None:
    if d.label in humans:
        return f"human:{d.label}" if d.confidence >= vision.human_min_confidence else None
    policy = species.get(d.label)
    if policy is None:
        return f"unknown:{d.label}" if d.confidence >= vision.unknown_block_confidence else None
    if not policy.allowed:
        return f"protected:{d.label}" if d.confidence >= vision.unknown_block_confidence else None
    return None


class TargetConfirmer:
    """Confirms a target only after several consistent results."""

    def __init__(self, confirm_frames: int, max_missed_frames: int) -> None:
        self._confirm = confirm_frames
        self._max_missed = max_missed_frames
        self.reset()

    def reset(self) -> None:
        self._label: str | None = None
        self._hits = 0
        self._misses = 0

    @property
    def hits(self) -> int:
        return self._hits

    def update(self, assessment: FrameAssessment) -> Candidate | None:
        if assessment.blocked:
            self.reset()
            return None
        best = assessment.best
        if best is None:
            self._misses += 1
            if self._misses > self._max_missed:
                self.reset()
            return None
        if best.label != self._label:
            self._label, self._hits = best.label, 0
        self._hits += 1
        self._misses = 0
        return best if self._hits >= self._confirm else None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    light_s: float = 0.0
    siren_s: float = 0.0


class DeterrencePolicy:
    def __init__(
        self,
        cfg: BeeGuardConfig,
        *,
        aiming_calibrated: bool = False,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._cfg = cfg
        self._aiming_calibrated = aiming_calibrated
        self._clock = clock
        self._activations: deque[float] = deque()

    def live_blockers(self) -> list[str]:
        """Why deterrence may not run on real actuators (empty = allowed)."""
        if not self._cfg.actuators_live:
            return []
        items = self._cfg.unvalidated_items() + self._cfg.unvalidated_policy_items()
        if not self._aiming_calibrated:
            items.append("aiming not calibrated (Stage 4)")
        return items

    def decide(self, target: Candidate) -> Decision:
        cfg = self._cfg.deterrence
        if not cfg.enabled:
            return Decision(False, "deterrence disabled in config")
        policy = cfg.species.get(target.label)
        if policy is None or not policy.allowed:
            return Decision(False, f"species {target.label!r} not allowed")
        blockers = self.live_blockers()
        if blockers:
            return Decision(False, "unvalidated on real hardware: " + ", ".join(blockers))
        now = self._clock()
        while self._activations and now - self._activations[0] > 3600.0:
            self._activations.popleft()
        if len(self._activations) >= cfg.max_activations_per_hour:
            return Decision(False, "hourly activation limit reached")
        return Decision(True, "ok", light_s=policy.light_s, siren_s=policy.siren_s)

    def record_activation(self) -> None:
        self._activations.append(self._clock())
