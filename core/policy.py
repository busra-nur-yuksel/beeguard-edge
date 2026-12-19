"""Detection assessment, multi-frame target confirmation and the deterrence
permission policy. Pure logic: no hardware, no threads, no I/O.

Rules (all must hold before any deterrence):

* A human (``human_min_confidence`` or above) never triggers anything by
  itself and does not block the assessment; it puts the system in "human
  present" mode instead. With a human in view an output may only run if its
  human-safety conditions were verified (``[human_safety]``, Stage 6); the
  projector additionally needs every human to be outside the beam clearance.
  Outputs whose safety cannot be verified stay / are switched off.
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

import time
from collections import deque
from dataclasses import dataclass

import math

from config import AimingConfig, BeeGuardConfig, HumanSafetyConfig, SpeciesPolicy, VisionConfig
from core.persist import MemoryStateStore, StateStore
from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.types import Detection, VisionResult


@dataclass(frozen=True)
class Candidate:
    label: str
    confidence: float
    bbox: tuple[float, float, float, float]
    policy: SpeciesPolicy


@dataclass(frozen=True)
class HumanSighting:
    """A human detection: used for safety decisions on the device only (never sent)."""

    confidence: float
    bbox: tuple[float, float, float, float]


@dataclass(frozen=True)
class FrameAssessment:
    block_reason: str | None
    """e.g. 'unknown:cat', 'protected:hedgehog'; None = not blocked. Humans do not block."""
    candidates: tuple[Candidate, ...]
    """Qualifying target detections, best first (priority, then confidence)."""
    humans: tuple[HumanSighting, ...] = ()
    """Humans at or above vision.human_min_confidence, most confident first."""

    @property
    def human_present(self) -> bool:
        return bool(self.humans)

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
    human_labels = set(vision.human_labels)
    block: str | None = None
    candidates: list[Candidate] = []
    humans: list[HumanSighting] = []
    for d in result.detections:
        if d.label in human_labels:
            if d.confidence >= vision.human_min_confidence:
                humans.append(HumanSighting(d.confidence, d.bbox))
            continue
        reason = _block_reason(d, vision, species)
        if reason is not None:
            block = block or reason
            continue
        policy = species.get(d.label)
        if policy is not None and policy.allowed and d.confidence >= policy.min_confidence:
            candidates.append(Candidate(d.label, d.confidence, d.bbox, policy))
    candidates.sort(key=lambda c: (c.policy.priority, c.confidence), reverse=True)
    humans.sort(key=lambda h: h.confidence, reverse=True)
    return FrameAssessment(block, tuple(candidates), tuple(humans))


def beam_distance(aim_x: float, aim_y: float, bbox: tuple[float, float, float, float]) -> float:
    """Image distance (fraction of the frame) from the boresight to the nearest bbox point."""
    dx = max(bbox[0] - aim_x, 0.0, aim_x - bbox[2])
    dy = max(bbox[1] - aim_y, 0.0, aim_y - bbox[3])
    return math.hypot(dx, dy)


def human_safe_outputs(
    humans: tuple[HumanSighting, ...],
    human_present: bool,
    safety: HumanSafetyConfig,
    aiming: AimingConfig,
) -> dict[str, tuple[bool, str]]:
    """Per output: may it run with the current human situation? (ok, reason if not)."""
    if not human_present:
        return {"light": (True, ""), "siren": (True, "")}
    if not safety.siren_with_human_validated:
        siren = (False, "siren not verified safe with a human present (Stage 6)")
    else:
        siren = (True, "")
    if not safety.light_with_human_validated:
        light = (False, "projector not verified safe with a human present (Stage 6)")
    elif any(beam_distance(aiming.aim_x, aiming.aim_y, h.bbox) < safety.light_beam_clearance
             for h in humans):
        light = (False, "human too close to the projector beam")
    else:
        light = (True, "")
    return {"light": light, "siren": siren}


def _block_reason(d: Detection, vision: VisionConfig, species: dict[str, SpeciesPolicy]) -> str | None:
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


HOUR_S = 3600.0


class DeterrencePolicy:
    """Deterrence permission, per output, with limits that survive restarts.

    * Activations of the current run are counted on the monotonic clock.
    * Activations and the cooldown end of previous runs come from the state
      store (wall clock). Without an RTC the wall clock may jump; times in
      the future are treated as "now" (conservative), and a carried-over
      cooldown never exceeds ``controller.cooldown_s`` from startup.
    * On real actuators each output needs its own permission; the siren
      additionally needs validated human detection and a validated
      surrounding (it is omnidirectional, the camera is not).
    """

    def __init__(
        self,
        cfg: BeeGuardConfig,
        *,
        aiming_calibrated: bool = False,
        clock: Clock = DEFAULT_CLOCK,
        wall_clock: Clock = time.time,
        store: StateStore | None = None,
    ) -> None:
        self._cfg = cfg
        self._aiming_calibrated = aiming_calibrated
        self._clock = clock
        self._wall = wall_clock
        self._store: StateStore = store if store is not None else MemoryStateStore()
        self._activations: deque[float] = deque()
        state = self._store.load()
        now_wall = self._wall()
        self._previous: list[float] = []
        for t in state.get("activations_wall", []):
            if isinstance(t, (int, float)):
                self._previous.append(min(float(t), now_wall))
        cooldown = state.get("cooldown_until_wall")
        self._carried_cooldown: float | None = None
        if isinstance(cooldown, (int, float)) and cooldown > now_wall:
            self._carried_cooldown = min(float(cooldown), now_wall + cfg.controller.cooldown_s)
        if self._store.corrupt:  # unknown history: behave as if a deterrence just ended
            self._carried_cooldown = now_wall + cfg.controller.cooldown_s

    # ---- permissions ---------------------------------------------------------

    def live_blockers(self) -> list[str]:
        """Why deterrence may not run on real actuators (empty = allowed)."""
        if not self._cfg.actuators_live:
            return []
        items = self._cfg.unvalidated_items() + self._cfg.unvalidated_policy_items()
        if not self._aiming_calibrated:
            items.append("aiming not calibrated (Stage 4)")
        return items

    def outputs_permitted(self) -> dict[str, bool]:
        """Which outputs may be switched automatically (mock/dry-run: simulated, always)."""
        if not self._cfg.actuators_live:
            return {"light": True, "siren": True}
        perms = self._cfg.permissions
        return {
            "light": perms.light,
            "siren": (
                perms.siren
                and perms.siren_environment_validated
                and self._cfg.vision.human_detection_validated
            ),
        }

    # ---- decision ----------------------------------------------------------------

    def _recent_count(self) -> int:
        now = self._clock()
        while self._activations and now - self._activations[0] > HOUR_S:
            self._activations.popleft()
        now_wall = self._wall()
        previous = sum(1 for t in self._previous if now_wall - t <= HOUR_S)
        return len(self._activations) + previous

    def decide(
        self,
        target: Candidate,
        humans: tuple[HumanSighting, ...] = (),
        human_present: bool = False,
    ) -> Decision:
        cfg = self._cfg.deterrence
        if not cfg.enabled:
            return Decision(False, "deterrence disabled in config")
        policy = cfg.species.get(target.label)
        if policy is None or not policy.allowed:
            return Decision(False, f"species {target.label!r} not allowed")
        blockers = self.live_blockers()
        if blockers:
            return Decision(False, "unvalidated on real hardware: " + ", ".join(blockers))
        if self._carried_cooldown is not None and self._wall() < self._carried_cooldown:
            return Decision(False, "cooldown carried over from a previous run")
        if self._recent_count() >= cfg.max_activations_per_hour:
            return Decision(False, "hourly activation limit reached")
        permitted = self.outputs_permitted()
        light_s = policy.light_s if permitted["light"] else 0.0
        siren_s = policy.siren_s if permitted["siren"] else 0.0
        if light_s <= 0 and siren_s <= 0:
            missing = [n for n, ok in permitted.items() if not ok]
            return Decision(False, "no output permitted on real hardware: " + ", ".join(missing))
        safe = human_safe_outputs(humans, human_present or bool(humans),
                                  self._cfg.human_safety, self._cfg.aiming)
        unsafe = [why for name, (ok, why) in safe.items()
                  if not ok and (light_s if name == "light" else siren_s) > 0]
        if not safe["light"][0]:
            light_s = 0.0
        if not safe["siren"][0]:
            siren_s = 0.0
        if light_s <= 0 and siren_s <= 0:
            return Decision(False, "human present: " + "; ".join(unsafe))
        return Decision(True, "ok" if not unsafe else "ok (human present: " + "; ".join(unsafe) + ")",
                        light_s=light_s, siren_s=siren_s)

    # ---- bookkeeping ---------------------------------------------------------------

    def record_activation(self) -> None:
        self._activations.append(self._clock())
        self._persist(extra_activation=True)

    def note_cooldown(self, seconds: float) -> None:
        """Remember when the current cooldown ends (survives a restart)."""
        self._persist(cooldown_until=self._wall() + seconds)

    def _persist(self, *, extra_activation: bool = False, cooldown_until: float | None = None) -> None:
        state = self._store.load() if not self._store.corrupt else {}
        now_wall = self._wall()
        acts = [t for t in state.get("activations_wall", [])
                if isinstance(t, (int, float)) and now_wall - t <= HOUR_S]
        if extra_activation:
            acts.append(now_wall)
        state["activations_wall"] = acts
        if cooldown_until is not None:
            state["cooldown_until_wall"] = cooldown_until
        self._store.save(state)
