"""Two-channel relay board: the single owner of the projector/siren outputs.

Safety rules enforced here (independent of the controller):

* Active-low conversion happens only in :meth:`RelayBoard.level_for`.
* All channels are driven OFF on open, close, fault and timeout.
* Every ON has a deadline; it is capped by the channel's ``max_on_s`` and a
  repeated ON request never extends it (no indefinite activation).
* ``min_off_s`` blocks rapid re-switching (no relay strobe / PWM).
* A watchdog thread switches channels OFF when their deadline passes, or
  when the owner stops sending heartbeats while something is ON.
* Any write failure latches a fault; ON requests are refused until
  :meth:`reset_fault` is called explicitly.

LIMITATION: this is a *software* watchdog. It cannot protect against a
kernel/OS hang, a killed process or a power glitch. Physical fail-safe
(fuse, wiring, boot pin state) must be verified separately.
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass

from config import RelayChannelConfig
from hardware.interfaces import DEFAULT_CLOCK, Clock, DigitalOutput, HardwareError, HealthStatus

log = logging.getLogger(__name__)


class RelayError(HardwareError):
    """Relay request refused or relay hardware failed."""


@dataclass
class _ChannelState:
    on: bool = False
    deadline: float | None = None
    last_off_at: float | None = None
    activations: int = 0


class RelayBoard:
    def __init__(
        self,
        channels: Mapping[str, RelayChannelConfig],
        outputs: Mapping[str, DigitalOutput],
        *,
        active_low: bool = True,
        watchdog_period_s: float = 0.1,
        heartbeat_timeout_s: float = 0.0,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        if set(channels) != set(outputs):
            raise ValueError("channels and outputs must have the same names")
        self._channels = dict(channels)
        self._outputs = dict(outputs)
        self._active_low = active_low
        self._watchdog_period_s = watchdog_period_s
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._clock = clock
        self._state = {name: _ChannelState() for name in channels}
        self._lock = threading.RLock()
        self._opened = False
        self._closed = False
        self._fault: str | None = None
        self._last_heartbeat = clock()
        self._watchdog: threading.Thread | None = None
        self._stop = threading.Event()

    # ---- conversion -----------------------------------------------------

    @staticmethod
    def level_for(on: bool, active_low: bool) -> bool:
        """Electrical level for a logical state. Active-low: ON -> LOW."""
        return (not on) if active_low else on

    def off_level(self) -> bool:
        return self.level_for(False, self._active_low)

    # ---- lifecycle ------------------------------------------------------

    def open(self) -> None:
        with self._lock:
            if self._closed:
                raise RelayError("relay board already closed")
            failed = self.all_off(reason="open")
            if failed:
                raise RelayError(f"could not force OFF on open: {failed}")
            self._opened = True
            self._last_heartbeat = self._clock()
        log.info("relay board opened, all channels OFF")

    def start_watchdog(self) -> None:
        if self._watchdog is not None:
            return
        self._stop.clear()
        self._watchdog = threading.Thread(
            target=self._watchdog_loop, name="relay-watchdog", daemon=True
        )
        self._watchdog.start()

    def stop_watchdog(self) -> None:
        self._stop.set()
        if self._watchdog is not None:
            self._watchdog.join(timeout=2.0)
            self._watchdog = None

    def close(self) -> None:
        """Force all channels OFF, stop the watchdog, release the outputs."""
        with self._lock:
            if self._closed:
                return
            self.all_off(reason="close")
            self._opened = False
            self._closed = True
        self.stop_watchdog()
        for name, out in self._outputs.items():
            try:
                out.close()
            except Exception:  # best effort during shutdown
                log.exception("relay %s: output close failed", name)
        log.info("relay board closed")

    def __enter__(self) -> RelayBoard:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- commands -------------------------------------------------------

    def turn_on(self, name: str, duration_s: float) -> float:
        """Switch a channel ON for at most ``duration_s``; return the deadline.

        If the channel is already ON the existing deadline is kept (never
        extended). Raises :class:`RelayError` if the request is refused.
        """
        cfg = self._channel_cfg(name)
        if not (isinstance(duration_s, (int, float)) and math.isfinite(duration_s) and duration_s > 0):
            raise RelayError(f"relay {name}: duration must be a positive finite number")
        duration = min(float(duration_s), cfg.max_on_s)
        with self._lock:
            if not self._opened or self._closed:
                raise RelayError(f"relay {name}: board not open")
            if self._fault is not None:
                raise RelayError(f"relay {name}: refused, board in fault ({self._fault})")
            st = self._state[name]
            now = self._clock()
            self._last_heartbeat = now
            if st.on:
                assert st.deadline is not None
                return st.deadline
            if st.last_off_at is not None and now - st.last_off_at < cfg.min_off_s:
                raise RelayError(
                    f"relay {name}: refused, min_off_s={cfg.min_off_s} not elapsed (anti-strobe)"
                )
            try:
                self._outputs[name].write(self.level_for(True, self._active_low))
            except HardwareError as exc:
                self._enter_fault(f"{name} write failed: {exc}")
                raise RelayError(f"relay {name}: write failed, all OFF") from exc
            st.on = True
            st.deadline = now + duration
            st.activations += 1
            log.info("relay %s ON for %.2fs", name, duration)
            return st.deadline

    def turn_off(self, name: str, reason: str = "request") -> None:
        self._channel_cfg(name)
        with self._lock:
            try:
                self._write_off(name, reason)
            except HardwareError as exc:
                self._enter_fault(f"{name} OFF write failed: {exc}")
                raise RelayError(f"relay {name}: OFF write failed") from exc

    def all_off(self, reason: str = "request") -> list[str]:
        """Best-effort OFF on every channel. Returns names that failed.

        Never raises for hardware errors: during shutdown every channel must
        be attempted. Failures latch a fault.
        """
        failed: list[str] = []
        with self._lock:
            for name in self._outputs:
                try:
                    self._write_off(name, reason)
                except HardwareError:
                    log.exception("relay %s: OFF failed (%s)", name, reason)
                    failed.append(name)
            if failed and self._fault is None:
                self._fault = f"OFF failed on {failed}"
        return failed

    def heartbeat(self) -> None:
        """Owner liveness signal; required while any channel is ON."""
        with self._lock:
            self._last_heartbeat = self._clock()

    def check_timeouts(self) -> list[str]:
        """Switch OFF expired channels (and everything on heartbeat loss)."""
        expired: list[str] = []
        with self._lock:
            if not self._opened:
                return expired
            now = self._clock()
            for name, st in self._state.items():
                if st.on and st.deadline is not None and now >= st.deadline:
                    expired.append(name)
            for name in expired:
                try:
                    self._write_off(name, "timeout")
                except HardwareError as exc:
                    self._enter_fault(f"{name} timeout OFF failed: {exc}")
            if (
                self._heartbeat_timeout_s > 0
                and self.any_on
                and now - self._last_heartbeat > self._heartbeat_timeout_s
            ):
                log.warning("relay heartbeat lost for %.2fs: all OFF", now - self._last_heartbeat)
                lost = [n for n, st in self._state.items() if st.on]
                self.all_off(reason="heartbeat lost")
                expired.extend(n for n in lost if n not in expired)
        return expired

    def fault(self, reason: str) -> None:
        """Latch a fault from outside (e.g. controller); forces all OFF."""
        with self._lock:
            self._enter_fault(reason)

    def reset_fault(self) -> None:
        """Clear a latched fault. Only allowed when all outputs are OFF."""
        with self._lock:
            if self.any_on:
                raise RelayError("cannot reset fault while a channel is ON")
            failed = self.all_off(reason="fault reset check")
            if failed:
                raise RelayError(f"cannot reset fault: OFF still failing on {failed}")
            log.warning("relay fault cleared (was: %s)", self._fault)
            self._fault = None

    # ---- queries --------------------------------------------------------

    def is_on(self, name: str) -> bool:
        self._channel_cfg(name)
        return self._state[name].on

    @property
    def any_on(self) -> bool:
        return any(st.on for st in self._state.values())

    @property
    def fault_reason(self) -> str | None:
        return self._fault

    @property
    def channel_names(self) -> tuple[str, ...]:
        return tuple(self._channels)

    def remaining_s(self, name: str) -> float:
        st = self._state[name]
        if not st.on or st.deadline is None:
            return 0.0
        return max(0.0, st.deadline - self._clock())

    def health(self) -> HealthStatus:
        details: dict[str, object] = {
            name: ("ON" if st.on else "OFF") for name, st in self._state.items()
        }
        if self._fault is not None:
            return HealthStatus(False, f"fault: {self._fault}", details)
        if not self._opened:
            return HealthStatus(False, "not open", details)
        if self._watchdog is None or not self._watchdog.is_alive():
            return HealthStatus(False, "watchdog not running", details)
        return HealthStatus(True, "ok", details)

    # ---- internals ------------------------------------------------------

    def _channel_cfg(self, name: str) -> RelayChannelConfig:
        try:
            return self._channels[name]
        except KeyError:
            raise RelayError(f"unknown relay channel {name!r}") from None

    def _write_off(self, name: str, reason: str) -> None:
        """Drive OFF. Raises HardwareError; state is OFF only after success."""
        st = self._state[name]
        self._outputs[name].write(self.off_level())
        if st.on:
            log.info("relay %s OFF (%s)", name, reason)
            st.last_off_at = self._clock()
        st.on = False
        st.deadline = None

    def _enter_fault(self, reason: str) -> None:
        if self._fault is None:
            self._fault = reason
        log.error("relay FAULT: %s -> all OFF", reason)
        self.all_off(reason="fault")

    def _watchdog_loop(self) -> None:
        while not self._stop.wait(self._watchdog_period_s):
            try:
                self.check_timeouts()
            except Exception:
                log.exception("relay watchdog error: forcing all OFF")
                self.all_off(reason="watchdog error")


class RelayActuator:
    """Thin named wrapper; the relay board stays the single owner of the pin."""

    def __init__(self, board: RelayBoard, channel: str) -> None:
        if channel not in board.channel_names:
            raise ValueError(f"relay channel {channel!r} not configured")
        self._board = board
        self.channel = channel

    def activate(self, duration_s: float) -> float:
        """Switch ON for at most ``duration_s`` (capped by config). Returns deadline."""
        return self._board.turn_on(self.channel, duration_s)

    def deactivate(self, reason: str = "request") -> None:
        self._board.turn_off(self.channel, reason)

    @property
    def is_active(self) -> bool:
        return self._board.is_on(self.channel)

    @property
    def remaining_s(self) -> float:
        return self._board.remaining_s(self.channel)
