"""Central controller: the single decision point for the safety policy.

The controller is driven by :meth:`Controller.tick`, called periodically by
:meth:`Controller.run`. A tick never blocks: vision results are read from a
background worker with :meth:`VisionFeed.latest`, the PIR is sampled once,
and servos/relays are commanded with non-blocking calls. Every tick sends
the relay heartbeat, so if the loop stalls the relay watchdog switches all
outputs OFF on its own.

States and allowed transitions (any non-terminal state may also go to
FAULT or SHUTDOWN)::

    IDLE ──motion──> DETECTING ──confirmed──> TRACKING ──allowed──> DETERRENCE
     ^                  │ timeout / camera        │ lost / blocked       │ done / lost /
     │                  v                         v -> DETECTING         │ blocked / error
     └──────────── (IDLE) <──── COOLDOWN <────────┴── max tracking ──────┘
    FAULT ──manual reset──> IDLE

Error handling:
* transient (PIR read error, camera unreliable, relay request refused):
  outputs OFF, back to a safe state, automatic recovery; more than
  ``max_transient_errors`` within ``transient_window_s`` -> FAULT.
* critical (relay/servo hardware failure, vision worker died, unexpected
  exception): outputs OFF, relay fault latched, FAULT until
  :meth:`Controller.request_reset` is called by an operator.
"""

from __future__ import annotations

import logging
import threading
from enum import Enum
from typing import Any

from config import BeeGuardConfig
from core.deterrence import DeterrenceSession
from core.events import EventRecorder
from core.faults import TransientErrorTracker
from core.policy import Candidate, DeterrencePolicy, FrameAssessment, TargetConfirmer, assess_result
from hardware.factory import Hardware
from hardware.interfaces import DEFAULT_CLOCK, Clock, HardwareError, MotionEvent
from hardware.relay import RelayError
from hardware.servo import ServoError
from vision.types import VisionResult
from vision.worker import VisionFeed

log = logging.getLogger(__name__)

VISION_HEALTH_CHECK_S = 1.0


class State(str, Enum):
    IDLE = "IDLE"
    DETECTING = "DETECTING"
    TRACKING = "TRACKING"
    DETERRENCE = "DETERRENCE"
    COOLDOWN = "COOLDOWN"
    FAULT = "FAULT"
    SHUTDOWN = "SHUTDOWN"


TRANSITIONS: dict[State, frozenset[State]] = {
    State.IDLE: frozenset({State.DETECTING}),
    State.DETECTING: frozenset({State.IDLE, State.TRACKING}),
    State.TRACKING: frozenset({State.DETECTING, State.DETERRENCE, State.COOLDOWN}),
    State.DETERRENCE: frozenset({State.COOLDOWN}),
    State.COOLDOWN: frozenset({State.IDLE}),
    State.FAULT: frozenset({State.IDLE}),
    State.SHUTDOWN: frozenset(),
}
ALWAYS_ALLOWED = frozenset({State.FAULT, State.SHUTDOWN})


def is_transition_allowed(src: State, dst: State) -> bool:
    if src is State.SHUTDOWN:
        return False
    return dst in TRANSITIONS[src] or dst in ALWAYS_ALLOWED


class TransitionError(RuntimeError):
    pass


class StartupError(RuntimeError):
    pass


class VisionStatus(str, Enum):
    OK = "ok"  # fresh, usable frame
    UNUSABLE = "unusable"  # camera works, but frames are rejected (dark, blurry, ...)
    PENDING = "pending"  # activated, first result not yet due
    UNRELIABLE = "unreliable"  # no fresh frame at all (camera/model failure or hang)


class Controller:
    def __init__(
        self,
        cfg: BeeGuardConfig,
        hardware: Hardware,
        vision: VisionFeed,
        recorder: EventRecorder,
        *,
        aiming_calibrated: bool = False,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._cfg = cfg
        self._hw = hardware
        self._vision = vision
        self._rec = recorder
        self._clock = clock
        self._policy = DeterrencePolicy(cfg, aiming_calibrated=aiming_calibrated, clock=clock)
        self._confirmer = TargetConfirmer(cfg.vision.confirm_frames, cfg.vision.max_missed_frames)
        self._errors = TransientErrorTracker(
            cfg.controller.max_transient_errors, cfg.controller.transient_window_s, clock
        )
        self._session = DeterrenceSession(
            {"light": hardware.projector, "siren": hardware.siren},
            max_session_s=cfg.deterrence.max_session_s,
            clock=clock,
        )
        self._state = State.SHUTDOWN  # becomes IDLE in start()
        self._started = False
        self._shutdown_done = False
        self._entered_at = clock()
        self._fault_reason: str | None = None

        # per-episode bookkeeping
        self._detect_deadline = 0.0
        self._tracking_deadline = 0.0
        self._target: Candidate | None = None
        self._target_seen_at = 0.0
        self._vision_active_since = 0.0
        self._last_ok_at: float | None = None
        self._last_alive_at: float | None = None
        self._last_rejected: tuple[str, ...] = ()
        # Deterrence only on frames a human detector has checked, whenever one is
        # configured, and always on real actuators.
        self._require_human_check = cfg.vision.human_model.enabled or cfg.actuators_live
        self._last_result_key: tuple[int, float] | None = None
        self._last_block: str | None = None
        self._last_deny: str | None = None
        self._suppressed_motion = 0
        self._next_vision_check = 0.0
        self._stop = threading.Event()
        self.ticks = 0
        self.loop_overruns = 0

    # ---- public API ---------------------------------------------------------

    @property
    def state(self) -> State:
        return self._state

    @property
    def fault_reason(self) -> str | None:
        return self._fault_reason

    @property
    def target(self) -> Candidate | None:
        return self._target

    def snapshot(self) -> dict[str, Any]:
        return {
            "state": self._state.value,
            "target": None if self._target is None else self._target.label,
            "fault": self._fault_reason,
            "transient_errors_in_window": self._errors.count(),
            "relays": self._hw.relays.health().details,
            "ticks": self.ticks,
        }

    def start(self) -> None:
        """Open hardware (relays forced OFF first), check health, start vision."""
        if self._started:
            return
        self._started = True
        self._rec.record(
            "startup",
            mode=self._cfg.system.mode,
            dry_run=self._cfg.system.dry_run,
            profile=self._cfg.system.profile,
            deterrence_enabled=self._cfg.deterrence.enabled,
            actuators_live=self._cfg.actuators_live,
            backends=self._hw.backends,
            unvalidated=self._cfg.unvalidated_items() + self._cfg.unvalidated_policy_items(),
        )
        try:
            self._hw.open()
        except Exception as exc:
            self._rec.record("startup_failed", error=repr(exc))
            raise StartupError(f"hardware open failed: {exc}") from exc
        self._state = State.IDLE
        self._entered_at = self._clock()
        self._vision.set_active(False)
        self._vision.start()
        unhealthy = {n: s.summary for n, s in self._hw.health().items() if not s.ok}
        if unhealthy:
            self._critical(f"startup health check failed: {unhealthy}")
            return
        live_blockers = self._policy.live_blockers()
        if self._cfg.actuators_live and not self._cfg.vision.human_model.enabled:
            live_blockers.append("human detector not configured")
        if self._cfg.deterrence.enabled and live_blockers:
            self._rec.record("deterrence_blocked_on_live_hardware", blockers=live_blockers)
        self._rec.record("state", src=None, dst=State.IDLE.value, reason="startup")

    def tick(self) -> None:
        """One non-blocking control step."""
        if self._state is State.SHUTDOWN:
            return
        self.ticks += 1
        try:
            relays = self._hw.relays
            relays.heartbeat()
            relays.check_timeouts()
            if self._state is State.FAULT:
                return
            now = self._clock()
            self._check_vision_worker(now)
            motion = self._poll_motion()
            self._hw.pan_tilt.update()
            result = self._take_new_result()
            handler = {
                State.IDLE: self._on_idle,
                State.DETECTING: self._on_detecting,
                State.TRACKING: self._on_tracking,
                State.DETERRENCE: self._on_deterrence,
                State.COOLDOWN: self._on_cooldown,
            }[self._state]
            handler(now, motion, result)
        except ServoError as exc:
            self._critical(f"servo failure: {exc}")
        except RelayError as exc:
            self._critical(f"relay failure: {exc}")
        except Exception as exc:  # anything unexpected is critical
            log.exception("unexpected error in tick")
            self._critical(f"unexpected error in {self._state.value}: {exc!r}")

    def request_reset(self) -> bool:
        """Operator action: leave FAULT if the hardware allows it."""
        if self._state is not State.FAULT:
            return False
        servo_fault = self._hw.pan_tilt.fault_reason
        if servo_fault:
            self._rec.record("reset_refused", reason=f"servo fault needs restart: {servo_fault}")
            return False
        try:
            self._hw.relays.reset_fault()
        except RelayError as exc:
            self._rec.record("reset_refused", reason=str(exc))
            return False
        self._errors.reset()
        self._rec.record("fault_reset", previous=self._fault_reason)
        self._fault_reason = None
        self._transition(State.IDLE, "manual reset")
        return True

    def request_stop(self) -> None:
        """Thread/signal-safe: ask :meth:`run` to exit and shut down."""
        self._stop.set()

    def run(self, max_duration_s: float | None = None) -> None:
        """Tick periodically until stopped; always shuts down safely."""
        period = self._cfg.controller.loop_period_s
        started = self._clock()
        try:
            if not self._started:
                self.start()
            while not self._stop.is_set() and self._state is not State.SHUTDOWN:
                t0 = self._clock()
                self.tick()
                if max_duration_s is not None and self._clock() - started >= max_duration_s:
                    break
                elapsed = self._clock() - t0
                if elapsed > period:
                    self.loop_overruns += 1
                self._stop.wait(max(0.0, period - elapsed))
        finally:
            self.shutdown("run loop exit")

    def shutdown(self, reason: str) -> None:
        """Outputs OFF first, then hardware close, then vision. Idempotent."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        prev = self._state
        self._state = State.SHUTDOWN
        was_running = self._session.running
        self._session.stop("shutdown")
        if was_running:
            self._rec.record("deterrence_stopped", label=self._session.label, reason="shutdown")
        self._hw.close()  # relays OFF and released first
        self._vision.set_active(False)
        try:
            self._vision.stop()
        except Exception:
            log.exception("vision stop failed")
        if prev is not State.SHUTDOWN:
            self._rec.record("state", src=prev.value, dst=State.SHUTDOWN.value, reason=reason)
        self._rec.record("shutdown", reason=reason, ticks=self.ticks, overruns=self.loop_overruns)
        self._rec.close()

    # ---- state handlers -------------------------------------------------------

    def _on_idle(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        if motion is not None:
            self._transition(State.DETECTING, f"motion from {motion.source}")

    def _on_detecting(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        if motion is not None:
            self._detect_deadline = now + self._cfg.controller.detecting_timeout_s
        status = self._vision_status(now)
        if status is VisionStatus.UNRELIABLE:
            self._transition(State.IDLE, "camera unreliable")
            self._transient("camera_unreliable", "no fresh vision result while detecting")
            return
        if result is not None and result.ok:  # UNUSABLE frames are simply skipped
            assessment = self._assess(result)
            target = self._confirmer.update(assessment)
            if target is not None:
                self._target = target
                self._rec.record(
                    "target_confirmed",
                    label=target.label,
                    confidence=round(target.confidence, 3),
                    bbox=target.bbox,
                    frames=self._confirmer.hits,
                )
                self._transition(State.TRACKING, f"target {target.label} confirmed")
                return
        if now >= self._detect_deadline:
            self._transition(State.IDLE, "detecting timeout")

    def _on_tracking(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        assert self._target is not None
        status = self._vision_status(now)
        if status is VisionStatus.UNUSABLE:
            self._transition(State.DETECTING, "image unusable while tracking")
            return
        if status is not VisionStatus.OK:
            self._transition(State.COOLDOWN, "camera unreliable while tracking")
            self._transient("camera_unreliable", "vision lost while tracking")
            return
        fresh: FrameAssessment | None = None
        if result is not None and result.ok:
            fresh = self._assess(result)
            if fresh.blocked:
                self._transition(State.DETECTING, f"blocked: {fresh.block_reason}")
                return
            seen = fresh.best_of(self._target.label)
            if seen is not None:
                self._target, self._target_seen_at = seen, now
        if now - self._target_seen_at > self._cfg.controller.target_lost_s:
            self._rec.record("target_lost", label=self._target.label, state=State.TRACKING.value)
            self._transition(State.DETECTING, "target lost")
            return
        if now >= self._tracking_deadline:
            self._transition(State.COOLDOWN, "max tracking time")
            return
        # Stage 4: aim the pan-tilt at the target here (closed-loop tracking).
        if fresh is None or fresh.best_of(self._target.label) is None:
            return  # decide only on a fresh frame that shows the target
        assert result is not None
        if self._require_human_check and not result.human_checked:
            self._deny("frame was not checked by the human detector")
            return
        decision = self._policy.decide(self._target)
        if not decision.allowed:
            self._deny(decision.reason)
            return
        self._start_deterrence(decision.light_s, decision.siren_s)

    def _deny(self, reason: str) -> None:
        if reason != self._last_deny:
            self._last_deny = reason
            label = None if self._target is None else self._target.label
            self._rec.record("deterrence_denied", label=label, reason=reason)

    def _on_deterrence(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        assert self._target is not None
        self._session.update()
        status = self._vision_status(now)
        if status is VisionStatus.UNUSABLE:
            self._end_deterrence("image unusable")
            return
        if status is not VisionStatus.OK:
            self._end_deterrence("camera unreliable")
            self._transient("camera_unreliable", "vision lost during deterrence")
            return
        if result is not None and result.ok:
            if self._require_human_check and not result.human_checked:
                self._end_deterrence("human check missing")
                return
            assessment = self._assess(result)
            if assessment.blocked:
                self._end_deterrence(f"blocked: {assessment.block_reason}")
                return
            seen = assessment.best_of(self._target.label)
            if seen is not None:
                self._target, self._target_seen_at = seen, now
        if now - self._target_seen_at > self._cfg.controller.target_lost_s:
            self._rec.record("target_lost", label=self._target.label, state=State.DETERRENCE.value)
            self._end_deterrence("target lost")
            return
        if self._session.finished():
            self._end_deterrence("completed")

    def _on_cooldown(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        if motion is not None:
            self._suppressed_motion += 1
        if now - self._entered_at >= self._cfg.controller.cooldown_s:
            self._transition(State.IDLE, "cooldown elapsed")

    # ---- deterrence -------------------------------------------------------------

    def _start_deterrence(self, light_s: float, siren_s: float) -> None:
        assert self._target is not None
        label = self._target.label
        try:
            self._session.start(label, {"light": light_s, "siren": siren_s})
        except RelayError as exc:
            if self._hw.relays.fault_reason:
                raise  # hardware failure -> critical (handled in tick)
            self._transition(State.COOLDOWN, "deterrence request refused")
            self._transient("relay_refused", str(exc))
            return
        self._policy.record_activation()
        self._rec.record(
            "deterrence_started",
            label=label,
            confidence=round(self._target.confidence, 3),
            light_s=light_s,
            siren_s=siren_s,
            live=self._cfg.actuators_live,
        )
        self._transition(State.DETERRENCE, f"deterring {label}")

    def _end_deterrence(self, reason: str) -> None:
        failed = self._session.stop(reason)
        started = self._session.started_at
        self._rec.record(
            "deterrence_stopped",
            label=self._session.label,
            reason=reason,
            duration_s=None if started is None else round(self._clock() - started, 3),
        )
        if failed:
            raise RelayError(f"OFF failed on {failed}")
        self._transition(State.COOLDOWN, reason)

    # ---- helpers -------------------------------------------------------------------

    def _transition(self, dst: State, reason: str) -> None:
        src = self._state
        if not is_transition_allowed(src, dst):
            raise TransitionError(f"illegal transition {src.value} -> {dst.value} ({reason})")
        now = self._clock()
        self._state = dst
        self._entered_at = now
        self._last_deny = None
        self._last_block = None
        self._rec.record("state", src=src.value, dst=dst.value, reason=reason)
        log.info("state %s -> %s (%s)", src.value, dst.value, reason)

        if dst is State.DETECTING:
            if src is State.IDLE:
                self._vision_active_since = now
                self._last_ok_at = None
                self._last_alive_at = None
                self._last_rejected = ()
                self._vision.set_active(True)
            self._detect_deadline = now + self._cfg.controller.detecting_timeout_s
            self._confirmer.reset()
            self._target = None
        elif dst is State.TRACKING:
            self._target_seen_at = now
            self._tracking_deadline = now + self._cfg.controller.max_tracking_s
        elif dst in (State.IDLE, State.COOLDOWN, State.FAULT):
            self._vision.set_active(False)
            self._target = None
            self._confirmer.reset()
            if dst is State.COOLDOWN:
                self._suppressed_motion = 0
            if dst is State.IDLE and src is State.COOLDOWN and self._suppressed_motion:
                self._rec.record("motion_suppressed_in_cooldown", count=self._suppressed_motion)

    def _poll_motion(self) -> MotionEvent | None:
        try:
            event = self._hw.pir.poll()
        except HardwareError as exc:
            self._transient("pir_read", str(exc))
            return None
        if event is not None:
            self._rec.record(
                "motion",
                source=event.source,
                state=self._state.value,
                coalesced_before=event.coalesced_before,
            )
        return event

    def _take_new_result(self) -> VisionResult | None:
        result = self._vision.latest()
        if result is None:
            return None
        key = (result.frame_id, result.completed_at)
        if key == self._last_result_key:
            return None
        self._last_result_key = key
        # Freshness is the age of the *image*, not of the inference result.
        if result.camera_alive:
            self._last_alive_at = result.captured_at
        if result.ok:
            self._last_ok_at = result.captured_at
            self._last_rejected = ()
        elif result.rejected:
            if result.rejected != self._last_rejected:
                self._last_rejected = result.rejected
                self._rec.record(
                    "vision_rejected",
                    reasons=list(result.rejected),
                    metrics=result.quality,
                    state=self._state.value,
                )
        else:
            self._rec.record("vision_error", error=result.error, state=self._state.value)
        return result

    def _vision_status(self, now: float) -> VisionStatus:
        stale = self._cfg.vision.result_stale_s
        if self._last_ok_at is not None and now - self._last_ok_at <= stale:
            return VisionStatus.OK
        if self._last_alive_at is not None and now - self._last_alive_at <= stale:
            return VisionStatus.UNUSABLE
        if self._last_alive_at is None and now - self._vision_active_since <= self._cfg.vision.startup_grace_s:
            return VisionStatus.PENDING
        return VisionStatus.UNRELIABLE

    def _check_vision_worker(self, now: float) -> None:
        if now < self._next_vision_check:
            return
        self._next_vision_check = now + VISION_HEALTH_CHECK_S
        status = self._vision.health()
        if not status.ok:
            self._critical(f"vision worker unhealthy: {status.summary}")

    def _assess(self, result: VisionResult) -> FrameAssessment:
        assessment = assess_result(result, self._cfg.vision, self._cfg.deterrence.species)
        if assessment.block_reason != self._last_block:
            self._last_block = assessment.block_reason
            if assessment.blocked:
                self._rec.record(
                    "deterrence_blocked",
                    reason=assessment.block_reason,
                    state=self._state.value,
                    frame_id=result.frame_id,
                )
        return assessment

    def _transient(self, kind: str, detail: str) -> None:
        exceeded = self._errors.add()
        self._rec.record("transient_error", kind=kind, detail=detail, count=self._errors.count())
        if exceeded:
            self._critical(f"too many transient errors (last: {kind})")

    def _critical(self, reason: str) -> None:
        log.error("CRITICAL: %s", reason)
        self._rec.record("critical_fault", reason=reason, state=self._state.value)
        self._session.stop("fault")
        try:
            self._hw.relays.fault(reason)
        except Exception:
            log.exception("relay fault latch failed")
        if self._state in (State.FAULT, State.SHUTDOWN):
            return
        self._fault_reason = reason
        self._transition(State.FAULT, reason)
