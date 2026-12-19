"""One bounded deterrence session (projector and/or siren).

Time limits are layered:
1. this session ends every output at its planned time and the whole
   session at ``max_session_s`` (checked on every controller tick);
2. the relay board caps every activation at ``max_on_s`` and its watchdog
   thread enforces it even if the controller stalls;
3. the relay heartbeat switches everything OFF if the control loop stops.
"""

from __future__ import annotations

import logging

from hardware.interfaces import DEFAULT_CLOCK, Clock
from hardware.relay import RelayActuator

log = logging.getLogger(__name__)


class DeterrenceSession:
    def __init__(
        self,
        outputs: dict[str, RelayActuator],
        *,
        max_session_s: float,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._outputs = outputs
        self._max_session_s = max_session_s
        self._clock = clock
        self._ends: dict[str, float] = {}
        self._deadline: float | None = None
        self.started_at: float | None = None
        self.label: str | None = None
        self.cut: dict[str, str] = {}  # outputs switched off early by the controller (reason)

    @property
    def running(self) -> bool:
        return self._deadline is not None

    def start(self, label: str, durations: dict[str, float]) -> None:
        """Switch ON each output with a positive duration.

        On any failure everything is switched OFF again and the error is
        re-raised (RelayError).
        """
        if self.running:
            raise RuntimeError("deterrence session already running")
        now = self._clock()
        self.started_at = now
        self.label = label
        self.cut = {}
        planned = {n: min(d, self._max_session_s) for n, d in durations.items() if d > 0}
        if not planned:
            raise ValueError("deterrence session without any output")
        self._deadline = now + max(planned.values())
        try:
            for name, duration in planned.items():
                self._outputs[name].activate(duration)
                self._ends[name] = now + duration
        except Exception:
            self.stop("start failed")
            raise
        log.info("deterrence started for %s: %s", label, planned)

    def update(self) -> None:
        """Stop outputs whose planned time has passed."""
        now = self._clock()
        for name, end in list(self._ends.items()):
            if now >= end:
                self._outputs[name].deactivate("session time")
                del self._ends[name]

    def active_outputs(self) -> list[str]:
        """Outputs of this session that are still planned and ON."""
        return [n for n in self._ends if self._outputs[n].is_active]

    def stop_output(self, name: str, reason: str) -> bool:
        """Switch ONE output OFF for the rest of the session (never back on: no strobe).

        Returns True if it was part of the running plan. Raises on relay failure.
        """
        if name not in self._ends:
            return False
        del self._ends[name]
        self.cut[name] = reason
        self._outputs[name].deactivate(reason)
        return True

    def finished(self) -> bool:
        if not self.running:
            return True
        assert self._deadline is not None
        if self._clock() >= self._deadline:
            return True
        # Outputs may already have been switched OFF by the relay watchdog.
        return not any(self._outputs[n].is_active for n in self._ends)

    def outcome(self) -> str:
        """Why a finished session ended: on plan, or cut early by relay protection (D2)."""
        now = self._clock()
        if self._deadline is not None and now >= self._deadline:
            return "completed"
        early = [n for n, end in self._ends.items() if now < end and not self._outputs[n].is_active]
        if early:
            return "outputs switched off early by relay protection: " + ", ".join(early)
        if self.cut:
            return "completed (switched off for human safety: " + ", ".join(sorted(self.cut)) + ")"
        return "completed"

    def stop(self, reason: str) -> list[str]:
        """Best-effort OFF of every output. Returns names that failed."""
        failed: list[str] = []
        for name, out in self._outputs.items():
            try:
                out.deactivate(reason)
            except Exception:
                log.exception("deterrence: OFF failed on %s", name)
                failed.append(name)
        self._ends.clear()
        self._deadline = None
        return failed
