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

import gc
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from config import BeeGuardConfig
from core.aiming import AimController, PoseHistory, SearchPlanner
from core.deterrence import DeterrenceSession
from core.events import EventRecorder
from core.faults import TransientErrorTracker
from core.persist import StateStore
from core.sdnotify import SystemdNotifier
from core.status_file import StatusFileWriter
from core.policy import (
    Candidate,
    DeterrencePolicy,
    FrameAssessment,
    TargetConfirmer,
    assess_result,
    human_safe_outputs,
)
from core.telemetry import TelemetryOutbox, build_status
from hardware.factory import Hardware
from hardware.interfaces import DEFAULT_CLOCK, Clock, HardwareError, HealthStatus, MotionEvent
from hardware.relay import RelayError
from hardware.servo import ServoError
from vision.tracking import TargetTracker, Track
from vision.types import VisionResult
from vision.worker import VisionFeed

log = logging.getLogger(__name__)

VISION_HEALTH_CHECK_S = 1.0
ACTIVE_STATES = frozenset({"DETECTING", "TRACKING", "DETERRENCE"})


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


def freeze_startup_heap() -> int:
    """Collect once, then move every surviving object to the permanent generation.

    The models, libraries and configuration loaded at startup live for the whole
    run; scanning them in every full collection paused all threads (measured
    ~0.1 s with both YOLO models on a desktop, ~0.48 s with a larger heap).
    Objects created later are still collected normally. Returns the frozen count.
    """
    gc.collect()
    gc.freeze()
    return gc.get_freeze_count()


@dataclass
class Episode:
    """One confirmed animal threat, from target_confirmed until the wake ends.

    ``episode_id`` is stable for every event of this threat and is used as the
    backend's externalEventId (idempotent create / update / resolve).
    """

    episode_id: str
    label: str
    started_mono: float
    confidence: float
    last_seen_mono: float
    deterrence_applied: bool = False
    outputs: set[str] = field(default_factory=set)
    deterrence_end_reason: str | None = None
    deterrence_ended_mono: float | None = None

    @property
    def method(self) -> str | None:
        """Backend deterrenceMethod: light | sound | light_sound (siren = "sound")."""
        if not self.outputs:
            return None
        if self.outputs == {"light"}:
            return "light"
        if self.outputs == {"siren"}:
            return "sound"
        return "light_sound"

    def result(self, target_lost_s: float) -> str:
        """Truthful outcome: never claims that the animal was driven away."""
        if not self.deterrence_applied:
            return "not_applied"
        reason = self.deterrence_end_reason or ""
        if reason == "target lost":
            return "no_longer_visible"
        ended = self.deterrence_ended_mono
        if reason.startswith("completed") and ended is not None and ended - self.last_seen_mono <= target_lost_s:
            return "still_detected"
        return "unknown"


class Controller:
    def __init__(
        self,
        cfg: BeeGuardConfig,
        hardware: Hardware,
        vision: VisionFeed,
        recorder: EventRecorder,
        *,
        aiming_calibrated: bool | None = None,
        clock: Clock = DEFAULT_CLOCK,
        wall_clock: Clock = time.time,
        state_store: StateStore | None = None,
        outbox: TelemetryOutbox | None = None,
        notifier: SystemdNotifier | None = None,
        status_writer: StatusFileWriter | None = None,
        media: Any = None,
    ) -> None:
        self._cfg = cfg
        self._hw = hardware
        self._vision = vision
        self._rec = recorder
        self._clock = clock
        calibrated = cfg.aiming.calibrated if aiming_calibrated is None else aiming_calibrated
        self._policy = DeterrencePolicy(
            cfg, aiming_calibrated=calibrated, clock=clock, wall_clock=wall_clock, store=state_store
        )
        self.outbox = outbox if outbox is not None else TelemetryOutbox(cfg.telemetry.outbox_size)
        self._notifier = notifier if notifier is not None else SystemdNotifier(env={})
        self._status_writer = status_writer
        # Stage 5E: media recorder (photos/clips). Only non-blocking hand-offs from here;
        # media problems never reach the safety logic.
        self._media = media
        self._media_extend_at: dict[str, float] = {}
        self._media_wake = False  # a media event was triggered during this wake
        self._media_post_until: float | None = None  # camera kept on in COOLDOWN for the post-roll
        self._next_status_file = 0.0
        self._tracker = TargetTracker(
            cfg.tracking,
            aim_point=(cfg.aiming.aim_x, cfg.aiming.aim_y),
            min_hits=cfg.vision.confirm_frames,
        )
        self._aimer = AimController(cfg.aiming, hardware.pan_tilt)
        self._poses = PoseHistory()
        self._search = SearchPlanner(cfg.search)
        self._aim_track_id: int | None = None
        self._target_track_id: int | None = None
        self._aim_reported: tuple[bool, bool] = (False, False)  # (aimed, out_of_reach)
        self._next_status = 0.0
        # "Human present" mode (user decision 19 Dec 2026): a human alone never
        # actuates; outputs need verified human-safety conditions; animal tracking
        # has priority; following a human needs its own permission. Released only
        # by fresh human-free checked frames after human_hold_s.
        self._human_present = False
        self._human_seen_at: float | None = None
        self._human_since: float | None = None
        self._human_clear_frames = 0
        self._human_notified = False
        self._human_max_conf = 0.0
        self.run_id = uuid.uuid4().hex[:12]  # episode ids are unique across restarts
        self._episode_seq = 0
        self._episode: Episode | None = None
        self._human_episode_id: str | None = None
        self._human_tracking_allowed = (
            cfg.human_safety.track
            and hardware.motion_permitted
            and (not cfg.actuators_live or cfg.permissions.human_tracking)
        )
        self._home_pending = False
        # Health (Y6), PIR re-check / wake cap (O3), motion compensation (O7)
        self._next_health = 0.0
        self._health: dict[str, HealthStatus] = {}
        self._health_alerts: dict[str, bool] = {}
        self._recheck_pending = False
        self._detect_started = 0.0
        self._last_frame_pose: tuple[float, float] | None = None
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
        self.loop_stalls = 0
        self.max_loop_gap_s = 0.0
        self._last_tick_at: float | None = None
        self._last_stall_logged: float | None = None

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

    @property
    def tracker(self) -> TargetTracker:
        return self._tracker

    @property
    def aimer(self) -> AimController:
        return self._aimer

    def status(self) -> dict[str, Any]:
        """Structured status (schema ``beeguard.status/3``), see core/telemetry.py.

        Pure in-memory work: no file system or network access (clock sync is
        added by the writer threads).
        """
        cfg = self._cfg
        perms = self._policy.outputs_permitted()
        ep = self._episode
        return build_status(
            device_id=cfg.telemetry.device_id,
            mono=self._clock(),
            state=self._state.value,
            track=self._tracker.selected if self._state.value in ACTIVE_STATES else None,
            aim=self._aimer.last,
            pan_tilt=self._hw.pan_tilt,
            relays=self._hw.relays,
            fault=self._fault_reason,
            tracks=len(self._tracker.tracks),
            live=cfg.actuators_live,
            motion_permitted=self._hw.motion_permitted,
            outputs_permitted=perms,
            health=self._health,
            run_id=self.run_id,
            mode={
                "system_mode": cfg.system.mode,
                "dry_run": cfg.system.dry_run,
                "profile": cfg.system.profile,
                "simulated": not cfg.actuators_live,
                "vision_source": cfg.vision.source,
                "deterrence_enabled": cfg.deterrence.enabled,
            },
            episode=None if ep is None else {
                "episode_id": ep.episode_id,
                "label": ep.label,
                "confidence": round(ep.confidence, 3),
                "started_mono": round(ep.started_mono, 3),
                "last_seen_mono": round(ep.last_seen_mono, 3),
                "deterrence_applied": ep.deterrence_applied,
            },
            permissions={
                "servo_motion": self._hw.motion_permitted,
                "human_tracking": self._human_tracking_allowed,
                "light": perms.get("light", False),
                "siren": perms.get("siren", False),
            },
            human={
                "present": self._human_present,
                "tracking_allowed": self._human_tracking_allowed,
                "notify": cfg.human_safety.notify,
            },
            loop={
                "ticks": self.ticks,
                "max_gap_s": round(self.max_loop_gap_s, 3),
                "stalls": self.loop_stalls,
                "overruns": self.loop_overruns,
            },
        )

    @property
    def episode(self) -> Episode | None:
        return self._episode

    def _next_episode_id(self, kind: str) -> str:
        self._episode_seq += 1
        return f"{kind}-{self.run_id}-{self._episode_seq}"

    def _begin_episode(self, now: float) -> None:
        assert self._target is not None
        if self._episode is not None:  # re-confirmed within the same wake (e.g. after search)
            self._episode.last_seen_mono = now
            return
        self._episode = Episode(self._next_episode_id("a"), self._target.label, now,
                                self._target.confidence, now)
        self._media_call("trigger", "animal", self._episode.episode_id, self._episode.label, now)

    def _end_episode(self, reason: str) -> None:
        ep = self._episode
        if ep is None:
            return
        self._episode = None
        self._media_call("end", ep.episode_id, self._clock())
        self._rec.record(
            "episode_ended",
            episode_id=ep.episode_id,
            label=ep.label,
            reason=reason,
            confidence=round(ep.confidence, 3),
            started_mono=round(ep.started_mono, 3),
            last_seen_mono=round(ep.last_seen_mono, 3),
            deterrence_applied=ep.deterrence_applied,
            deterrence_method=ep.method,
            deterrence_result=ep.result(self._cfg.controller.target_lost_s),
        )

    @property
    def human_present(self) -> bool:
        """Human safety mode: a human is or was just visible (no personal data)."""
        return self._human_present

    @property
    def human_tracking_allowed(self) -> bool:
        return self._human_tracking_allowed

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
        self._record_pose(self._entered_at)
        self._vision.set_active(False)
        try:
            self._vision.start()  # opens the camera now: faults surface at startup (Y7)
        except Exception as exc:
            self._critical(f"vision start failed: {exc}")
            return
        self._media_call("start")  # media thread (photos/clips); failures never block startup
        if not self._hw.motion_permitted:
            self._rec.record("servo_motion_not_permitted",
                             reason="permissions.servo_motion is false on real hardware")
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
            self._maybe_status_file(self._clock())  # in every state, FAULT included
            if self._state is State.FAULT:
                return
            now = self._clock()
            self._check_vision_worker(now)
            self._periodic_health(now)
            if self._state is State.FAULT:
                return
            motion = self._poll_motion()
            if self._hw.motion_permitted:
                self._hw.pan_tilt.update()
            self._record_pose(now)
            self._maybe_home()
            result = self._take_new_result()
            handler = {
                State.IDLE: self._on_idle,
                State.DETECTING: self._on_detecting,
                State.TRACKING: self._on_tracking,
                State.DETERRENCE: self._on_deterrence,
                State.COOLDOWN: self._on_cooldown,
            }[self._state]
            handler(now, motion, result)
            self._maybe_status(now)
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
            if self._cfg.controller.gc_freeze:
                freeze_startup_heap()
            self._notifier.ready()
            while not self._stop.is_set() and self._state is not State.SHUTDOWN:
                t0 = self._clock()
                self._note_loop_gap(t0)
                self.tick()
                # Only a completed tick feeds the systemd watchdog (K1).
                self._notifier.watchdog()
                if max_duration_s is not None and self._clock() - started >= max_duration_s:
                    break
                elapsed = self._clock() - t0
                if elapsed > period:
                    self.loop_overruns += 1
                self._stop.wait(max(0.0, period - elapsed))
        finally:
            self.shutdown("run loop exit")

    STALL_LOG_INTERVAL_S = 60.0

    def _note_loop_gap(self, now: float) -> None:
        """Measure tick-to-tick gaps (the relay heartbeat is fed once per tick)."""
        last, self._last_tick_at = self._last_tick_at, now
        if last is None:
            return
        gap = now - last
        self.max_loop_gap_s = max(self.max_loop_gap_s, gap)
        if gap < self._cfg.controller.loop_stall_warn_s:
            return
        self.loop_stalls += 1
        if self._last_stall_logged is None or now - self._last_stall_logged >= self.STALL_LOG_INTERVAL_S:
            self._last_stall_logged = now
            self._rec.record("loop_stall", gap_s=round(gap, 3), stalls=self.loop_stalls,
                             heartbeat_timeout_s=self._cfg.relay.heartbeat_timeout_s,
                             state=self._state.value)

    def shutdown(self, reason: str) -> None:
        """Outputs OFF first, then hardware close, then vision. Idempotent."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._notifier.stopping()
        prev = self._state
        self._state = State.SHUTDOWN
        was_running = self._session.running
        self._session.stop("shutdown")
        if was_running:
            if self._episode is not None:
                self._episode.deterrence_end_reason = "shutdown"
                self._episode.deterrence_ended_mono = self._clock()
            self._rec.record("deterrence_stopped", label=self._session.label, reason="shutdown",
                             episode_id=None if self._episode is None else self._episode.episode_id)
        self._end_episode("shutdown")
        self._hw.close()  # relays OFF and released first
        self._vision.set_active(False)
        try:
            self._vision.stop()
        except Exception:
            log.exception("vision stop failed")
        # Media last (outputs are already OFF): open clips are finished, bounded wait.
        self._media_call("stop", 10.0)
        if prev is not State.SHUTDOWN:
            self._rec.record("state", src=prev.value, dst=State.SHUTDOWN.value, reason=reason)
        self._rec.record("shutdown", reason=reason, ticks=self.ticks, overruns=self.loop_overruns,
                         loop_stalls=self.loop_stalls, max_loop_gap_s=round(self.max_loop_gap_s, 3))
        if self._status_writer is not None:
            try:
                self._status_writer.close(final=self.status())
            except Exception:
                log.exception("status file close failed")
        self._rec.close()

    # ---- state handlers -------------------------------------------------------

    def _on_idle(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        if motion is not None:
            self._recheck_pending = False
            self._transition(State.DETECTING, f"motion from {motion.source}")
        elif self._recheck_pending:
            # O3: a PIR that stays HIGH produces no new edge; look once more.
            self._recheck_pending = False
            self._rec.record("pir_recheck", reason="PIR still active after cooldown")
            self._transition(State.DETECTING, "PIR still active after cooldown")

    def _on_detecting(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        if motion is not None:  # extend, but never beyond max_detecting_s (O3)
            self._detect_deadline = min(
                now + self._cfg.controller.detecting_timeout_s,
                self._detect_started + self._cfg.controller.max_detecting_s,
            )
        status = self._vision_status(now)
        if status is VisionStatus.UNRELIABLE:
            self._transition(State.IDLE, "camera unreliable")
            self._transient("camera_unreliable", "no fresh vision result while detecting")
            return
        track: Track | None = None
        if result is not None and result.ok:  # UNUSABLE frames are simply skipped
            assessment = self._assess(result)
            track = self._follow(now, result, assessment)
            target = self._confirmer.update(assessment)
            if target is not None:
                chosen = self._tracker.select_label(target.label)
                self._target = chosen.as_candidate() if chosen is not None else target
                self._begin_episode(now)
                assert self._episode is not None
                self._rec.record(
                    "target_confirmed",
                    episode_id=self._episode.episode_id,
                    label=self._target.label,
                    confidence=round(self._target.confidence, 3),
                    bbox=self._target.bbox,
                    frames=self._confirmer.hits,
                    track_id=None if chosen is None else chosen.track_id,
                    status=self.status(),
                )
                self._transition(State.TRACKING, f"target {self._target.label} confirmed")
                return
        self._step_search(now, track)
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
        seen_now = False
        if result is not None and result.ok:
            fresh = self._assess(result)
            track = self._follow(now, result, fresh)
            if fresh.blocked:
                self._transition(State.DETECTING, f"blocked: {fresh.block_reason}")
                return
            seen_now = self._update_target(track, now)
        if now - self._target_seen_at > self._cfg.controller.target_lost_s:
            self._rec.record("target_lost", episode_id=None if self._episode is None else self._episode.episode_id,
                             label=self._target.label, state=State.TRACKING.value,
                             status=self.status())
            self._start_search(now)
            self._transition(State.DETECTING, "target lost")
            return
        if now >= self._tracking_deadline:
            self._transition(State.COOLDOWN, "max tracking time")
            return
        if fresh is None or not seen_now:
            return  # decide only on a fresh frame that shows the target
        assert result is not None
        if self._require_human_check and not result.human_checked:
            self._deny("frame was not checked by the human detector")
            return
        aim = self._aimer.last
        if aim is not None and aim.out_of_reach:
            self._deny("target outside the mechanical pan/tilt range")
            return
        if not self._aimer.aimed:
            self._deny("not aimed at the target yet")
            return
        decision = self._policy.decide(self._target, fresh.humans, self._human_present)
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
            track = self._follow(now, result, assessment)  # keeps tracking during deterrence
            if assessment.blocked:
                self._end_deterrence(f"blocked: {assessment.block_reason}")
                return
            if self._enforce_human_safety(assessment):
                return
            self._update_target(track, now)
        if now - self._target_seen_at > self._cfg.controller.target_lost_s:
            self._rec.record("target_lost", episode_id=None if self._episode is None else self._episode.episode_id,
                             label=self._target.label, state=State.DETERRENCE.value,
                             status=self.status())
            self._end_deterrence("target lost")
            return
        if self._aimer.off_target_for(now) > self._cfg.aiming.max_off_target_s:
            self._end_deterrence("lost aim on target")
            return
        if self._session.finished():
            self._end_deterrence(self._session.outcome())

    def _on_cooldown(self, now: float, motion: MotionEvent | None, result: VisionResult | None) -> None:
        if self._media_post_until is not None and now >= self._media_post_until:
            self._media_post_until = None
            self._media_wake = False
            self._vision.set_active(False)  # post-roll frames done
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
        self._tracker.locked = True  # no target switching while outputs are on
        ep = self._episode
        if ep is not None:
            ep.deterrence_applied = True
            ep.outputs = {n for n, d in (("light", light_s), ("siren", siren_s)) if d > 0}
        self._rec.record(
            "deterrence_started",
            episode_id=None if ep is None else ep.episode_id,
            method=None if ep is None else ep.method,
            label=label,
            confidence=round(self._target.confidence, 3),
            light_s=light_s,
            siren_s=siren_s,
            live=self._cfg.actuators_live,
            status=self.status(),
        )
        self._transition(State.DETERRENCE, f"deterring {label}")

    def _enforce_human_safety(self, assessment: FrameAssessment) -> bool:
        """With a human present, switch off every output not verified safe.

        Returns True if the deterrence ended because no output may keep running.
        """
        if not self._human_present:
            return False
        safe = human_safe_outputs(assessment.humans, True, self._cfg.human_safety, self._cfg.aiming)
        reasons = []
        for name in self._session.active_outputs():
            ok, why = safe[name]
            if ok:
                continue
            self._session.stop_output(name, why)
            reasons.append(why)
            self._rec.record("deterrence_output_stopped", label=self._session.label,
                             episode_id=None if self._episode is None else self._episode.episode_id,
                             output=name, reason=f"human present: {why}")
        if not reasons or self._session.active_outputs():
            return False  # nothing cut now (outputs ending on plan are handled by finished())
        self._end_deterrence("human present: " + "; ".join(reasons))
        return True

    def _end_deterrence(self, reason: str) -> None:
        failed = self._session.stop(reason)
        started = self._session.started_at
        ep = self._episode
        if ep is not None:
            ep.deterrence_end_reason = reason
            ep.deterrence_ended_mono = self._clock()
        self._rec.record(
            "deterrence_stopped",
            episode_id=None if ep is None else ep.episode_id,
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
        if dst in (State.COOLDOWN, State.IDLE, State.FAULT):
            self._end_episode(reason)

        if dst is State.DETECTING:
            self._home_pending = False  # aiming takes over
            if src is State.IDLE:
                self._detect_started = now
                self._last_frame_pose = None
                self._vision_active_since = now
                self._last_ok_at = None
                self._last_alive_at = None
                self._last_rejected = ()
                self._vision.set_active(True)
                self._tracker.reset()
                self._aimer.reset()
                self._aim_track_id = None
            self._detect_deadline = now + self._cfg.controller.detecting_timeout_s
            self._confirmer.reset()
            self._target = None
            self._target_track_id = None
            self._tracker.locked = False
        elif dst is State.TRACKING:
            self._target_seen_at = now
            self._tracking_deadline = now + self._cfg.controller.max_tracking_s
            selected = self._tracker.selected
            self._target_track_id = None if selected is None else selected.track_id
            self._search.stop()
        elif dst in (State.IDLE, State.COOLDOWN, State.FAULT):
            if dst is State.COOLDOWN and self._media_wake and self._media is not None \
                    and self._cfg.media.video_enabled:
                # Stage 5E: frames for the clip's post-roll only. COOLDOWN ignores all
                # vision results, so this changes nothing in the safety logic.
                self._media_post_until = now + self._cfg.media.post_s
            else:
                self._vision.set_active(False)
                self._media_post_until = None
            if dst is not State.COOLDOWN:
                self._media_wake = False
            self._target = None
            self._target_track_id = None
            self._confirmer.reset()
            self._tracker.reset()
            self._aimer.reset()
            self._aim_track_id = None
            self._aim_reported = (False, False)
            self._search.stop()
            self._last_frame_pose = None
            if dst is not State.FAULT and self._cfg.aiming.home_on_idle:
                self._home_pending = True  # executed only when motion is allowed (Y1)
                self._maybe_home()
            if dst is State.COOLDOWN:
                self._suppressed_motion = 0
                self._policy.note_cooldown(self._cfg.controller.cooldown_s)
            if (dst is State.IDLE and src is State.COOLDOWN
                    and self._cfg.controller.recheck_after_cooldown and self._hw.pir.active):
                self._recheck_pending = True
            if dst is State.IDLE and src is State.COOLDOWN and self._suppressed_motion:
                self._rec.record("motion_suppressed_in_cooldown", count=self._suppressed_motion)

    # ---- tracking / aiming ------------------------------------------------------

    def _record_pose(self, now: float) -> None:
        pan, tilt = self._hw.pan_tilt.pan.current_logical, self._hw.pan_tilt.tilt.current_logical
        if pan is not None and tilt is not None:
            self._poses.record(now, pan, tilt)

    def _motion_allowed(self) -> bool:
        """Automatic platform motion permitted on this hardware (aiming at an animal)."""
        return self._hw.motion_permitted

    def _maybe_home(self) -> None:
        # No automatic homing while a human is present (deferred until released).
        if (self._home_pending and self._motion_allowed() and not self._human_present
                and self._hw.pan_tilt.fault_reason is None):
            self._home_pending = False
            self._aimer.home()

    def _update_human_presence(self, now: float, result: VisionResult, assessment: FrameAssessment) -> None:
        if assessment.humans:
            if not self._human_present:
                self._human_present = True
                self._human_since = now
                self._human_notified = False
                self._human_max_conf = 0.0
                self._rec.record("human_safety_engaged", state=self._state.value)
            self._human_seen_at = now
            self._human_clear_frames = 0
            self._search.stop()  # no search sweeps while a human is around
            if self._human_notified and self._human_episode_id is not None:
                self._media_extend(self._human_episode_id, now)
            best = assessment.humans[0].confidence
            self._human_max_conf = max(self._human_max_conf, best)
            hs = self._cfg.human_safety
            if hs.notify and not self._human_notified and best >= hs.notify_min_confidence:
                self._human_notified = True
                # No position, no image reference, no count: owner notification only.
                self._human_episode_id = self._next_episode_id("h")
                self._media_call("trigger", "human", self._human_episode_id, None, now)
                self._rec.record("human_detected", human_episode_id=self._human_episode_id,
                                 state=self._state.value,
                                 confidence=round(best, 3), during_deterrence=self._session.running)
            return
        if not self._human_present:
            return
        if self._require_human_check and not result.human_checked:
            return  # an unchecked frame proves nothing
        self._human_clear_frames += 1
        a = self._cfg.aiming
        if (self._human_clear_frames >= a.human_clear_frames
                and self._human_seen_at is not None and now - self._human_seen_at >= a.human_hold_s):
            self._human_present = False
            self._rec.record("human_safety_released", clear_frames=self._human_clear_frames)
            if self._human_notified:
                if self._human_episode_id is not None:
                    self._media_call("end", self._human_episode_id, now)
                since = self._human_since if self._human_since is not None else now
                self._rec.record("human_cleared", human_episode_id=self._human_episode_id,
                                 duration_s=round(now - since, 1),
                                 max_confidence=round(self._human_max_conf, 3))

    def _stationary_since(self, pose_at_capture: tuple[float, float]) -> bool:
        """True if the platform has not moved since the frame was captured (incl. servo lag)."""
        pt = self._hw.pan_tilt
        if not pt.is_settled:
            return False
        cur = (pt.pan.current_logical, pt.tilt.current_logical)
        if cur[0] is None or cur[1] is None:
            return False
        return max(abs(cur[0] - pose_at_capture[0]), abs(cur[1] - pose_at_capture[1])) < 0.05

    def _frame_shift(self, result: VisionResult) -> tuple[float, float]:
        """Expected image shift caused by platform motion since the previous frame (O7)."""
        pose = self._poses.at(result.captured_at - self._cfg.aiming.servo_lag_s)
        previous, self._last_frame_pose = self._last_frame_pose, pose
        if pose is None or previous is None:
            return (0.0, 0.0)
        a = self._cfg.aiming
        return (-a.pan_sign * (pose[0] - previous[0]) / a.hfov_deg,
                a.tilt_sign * (pose[1] - previous[1]) / a.vfov_deg)

    HUMAN_AIM_KEY = -1  # aim "track id" used while following a human

    def _follow(self, now: float, result: VisionResult, assessment: FrameAssessment) -> Track | None:
        """Update tracks and aim at the selected animal (closed loop); animals first."""
        track = self._tracker.update(assessment.candidates, now, self._frame_shift(result))
        self._update_human_presence(now, result, assessment)
        if track is None or not track.matched:
            if self._human_present:
                self._follow_human(now, result, assessment)
            return track
        aim = self._aim_at(track.center, result, now, track.track_id)
        if aim is None:
            return track
        reported = (aim.aimed, aim.out_of_reach)
        if reported != self._aim_reported:
            if aim.aimed and not self._aim_reported[0]:
                self._rec.record("target_aimed", track_id=track.track_id, label=track.label,
                                 error_deg=[round(e, 2) for e in aim.error_deg])
            if aim.out_of_reach and not self._aim_reported[1]:
                self._rec.record("target_out_of_reach", track_id=track.track_id, label=track.label,
                                 target_deg=[round(a, 1) for a in aim.target_abs_deg])
            self._aim_reported = reported
        return track

    def _follow_human(self, now: float, result: VisionResult, assessment: FrameAssessment) -> None:
        """No animal in this frame but a human is present.

        Following the human needs its own permission and never happens while an
        animal target is confirmed or outputs are on (animal priority; the platform
        must not swing the projector towards a person). Otherwise: hold position.
        """
        follow = (self._human_tracking_allowed and assessment.humans
                  and self._target is None and not self._session.running)
        if follow:
            b = assessment.humans[0].bbox
            self._aim_at(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2), result, now, self.HUMAN_AIM_KEY)
        elif self._hw.motion_permitted and self._hw.pan_tilt.fault_reason is None:
            self._aimer.hold()  # stop where we are

    def _aim_at(self, center: tuple[float, float], result: VisionResult, now: float, key: int):  # type: ignore[no-untyped-def]
        if key != self._aim_track_id:
            self._aimer.reset()
            self._aim_reported = (False, False)
            self._aim_track_id = key
        if now - result.captured_at > self._cfg.aiming.max_pose_lag_s:
            return None  # too old to compensate for platform motion
        # Y3: the real servo lags the command; use the pose it had at capture time.
        pose = self._poses.at(result.captured_at - self._cfg.aiming.servo_lag_s)
        if pose is None:
            return None
        self._search.stop()
        return self._aimer.update(center, result.captured_at, pose, now,
                                  move=self._motion_allowed(), stationary=self._stationary_since(pose))

    def _update_target(self, track: Track | None, now: float) -> bool:
        """Follow the selected track; returns True if the target is visible in this frame."""
        if track is None or not track.matched:
            return False
        if self._target_track_id is not None and track.track_id != self._target_track_id:
            self._rec.record("target_switched", from_track=self._target_track_id,
                             to_track=track.track_id, label=track.label)
        self._target_track_id = track.track_id
        self._target = track.as_candidate()
        self._target_seen_at = now
        if self._episode is not None:
            self._episode.last_seen_mono = now
            self._episode.confidence = max(self._episode.confidence, self._target.confidence)
            self._media_extend(self._episode.episode_id, now)
        return True

    def _start_search(self, now: float) -> None:
        aim = self._aimer.last
        if aim is None or not self._cfg.search.enabled:
            return
        if self._human_present:
            self._rec.record("search_finished", found=False, reason="human present")
            return
        self._search.start(aim.target_abs_deg, self._aimer.target_velocity(), now)
        self._rec.record("search_started", origin_deg=[round(a, 1) for a in aim.target_abs_deg])

    def _step_search(self, now: float, track: Track | None) -> None:
        if not self._search.active or (track is not None and track.matched):
            return
        if not self._motion_allowed() or self._human_present:
            self._search.stop()
            reason = "human present" if self._human_present else "motion not allowed"
            self._rec.record("search_finished", found=False, reason=reason)
            return
        target = self._search.target(now)
        if target is None:
            self._rec.record("search_finished", found=False)
            self._aimer.hold()
            return
        if self._cfg.aiming.enabled:
            self._hw.pan_tilt.set_target(*target)

    def _media_call(self, name: str, *args: Any) -> None:
        """Non-blocking hand-off to the media recorder; failures are logged, never raised."""
        if self._media is None:
            return
        if name == "trigger":
            self._media_wake = True
        try:
            getattr(self._media, name)(*args)
        except Exception:
            log.exception("media %s failed (ignored by the controller)", name)

    def _media_extend(self, event_id: str, now: float) -> None:
        if now < self._media_extend_at.get(event_id, float("-inf")):
            return
        self._media_extend_at[event_id] = now + 0.5
        if len(self._media_extend_at) > 64:
            self._media_extend_at.clear()
        self._media_call("extend", event_id, now)

    def _maybe_status_file(self, now: float) -> None:
        if self._status_writer is None or now < self._next_status_file:
            return
        self._next_status_file = now + self._cfg.telemetry.status_interval_s
        self._status_writer.submit(self.status())  # in-memory hand-off; the writer thread does I/O

    def _maybe_status(self, now: float) -> None:
        if self._state.value not in ACTIVE_STATES or now < self._next_status:
            return
        self._next_status = now + self._cfg.events.telemetry_interval_s
        msg = self.outbox.publish(self.status())
        self._rec.record("status", **msg)

    def _periodic_health(self, now: float) -> None:
        """Y6: periodic hardware + software health; alerts are edge-triggered."""
        if now < self._next_health:
            return
        self._next_health = now + self._cfg.controller.health_check_s
        health = dict(self._hw.health())
        health["vision"] = self._vision.health()
        if self._media is not None:  # informational only: never a FAULT
            try:
                health["media"] = self._media.health()
            except Exception:
                health["media"] = HealthStatus(False, "media health unavailable", {})
        self._health = health
        for name, status in health.items():
            was_alert = self._health_alerts.get(name, False)
            if not status.ok and not was_alert:
                self._rec.record("health_alert", component=name, summary=status.summary)
            elif status.ok and was_alert:
                self._rec.record("health_recovered", component=name)
            self._health_alerts[name] = not status.ok
        critical = [n for n in ("relays", "pan_tilt", "vision") if not health[n].ok]
        if critical:
            self._critical("periodic health check failed: "
                           + "; ".join(f"{n}: {health[n].summary}" for n in critical))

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
