from __future__ import annotations

import time

import pytest

from config import RelayChannelConfig
from hardware.light import Projector
from hardware.mock import MockDigitalOutput
from hardware.relay import RelayBoard, RelayError
from hardware.siren import Siren

HIGH, LOW = True, False


def make_board(clock, *, heartbeat_timeout_s: float = 0.0, active_low: bool = True):  # type: ignore[no-untyped-def]
    channels = {
        "light": RelayChannelConfig("light", 17, max_on_s=10.0, min_off_s=2.0),
        "siren": RelayChannelConfig("siren", 22, max_on_s=5.0, min_off_s=2.0),
    }
    off = RelayBoard.level_for(False, active_low)
    outputs = {"light": MockDigitalOutput(17, off), "siren": MockDigitalOutput(22, off)}
    board = RelayBoard(
        channels,
        outputs,
        active_low=active_low,
        heartbeat_timeout_s=heartbeat_timeout_s,
        watchdog_period_s=0.01,
        clock=clock,
    )
    return board, outputs


# ---- active-low conversion -------------------------------------------------


def test_active_low_conversion() -> None:
    assert RelayBoard.level_for(on=True, active_low=True) is LOW
    assert RelayBoard.level_for(on=False, active_low=True) is HIGH
    assert RelayBoard.level_for(on=True, active_low=False) is HIGH
    assert RelayBoard.level_for(on=False, active_low=False) is LOW


def test_on_drives_low_and_off_drives_high(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("light", 3.0)
    assert out["light"].level is LOW
    assert out["siren"].level is HIGH
    board.turn_off("light")
    assert out["light"].level is HIGH


# ---- OFF on open / close / fault ------------------------------------------


def test_outputs_start_off_and_open_forces_off(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    assert out["light"].history == [HIGH]
    board.open()
    assert all(o.level is HIGH for o in out.values())
    assert LOW not in out["light"].history and LOW not in out["siren"].history


def test_close_forces_off_and_releases(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("light", 5.0)
    board.turn_on("siren", 5.0)
    board.close()
    assert out["light"].history[-1] is HIGH and out["siren"].history[-1] is HIGH
    assert out["light"].closed and out["siren"].closed
    with pytest.raises(RelayError):
        board.turn_on("light", 1.0)


def test_context_manager_turns_off_on_exception(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    with pytest.raises(ZeroDivisionError):
        with board:
            board.turn_on("siren", 2.0)
            1 / 0
    assert out["siren"].history[-1] is HIGH


def test_turn_on_refused_before_open(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    with pytest.raises(RelayError, match="not open"):
        board.turn_on("light", 1.0)
    assert out["light"].level is HIGH


def test_unknown_channel_refused(clock) -> None:  # type: ignore[no-untyped-def]
    board, _ = make_board(clock)
    board.open()
    with pytest.raises(RelayError, match="unknown"):
        board.turn_on("laser", 1.0)


@pytest.mark.parametrize("duration", [0, -1, float("inf"), float("nan")])
def test_invalid_duration_refused(clock, duration) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    with pytest.raises(RelayError, match="duration"):
        board.turn_on("light", duration)
    assert out["light"].level is HIGH


def test_write_failure_latches_fault_and_turns_all_off(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("siren", 3.0)
    out["light"].fail_writes = True
    with pytest.raises(RelayError, match="write failed"):
        board.turn_on("light", 3.0)
    assert board.fault_reason is not None
    assert out["siren"].level is HIGH
    assert not board.is_on("siren")
    out["light"].fail_writes = False
    with pytest.raises(RelayError, match="fault"):
        board.turn_on("siren", 1.0)


def test_external_fault_forces_off_and_reset_requires_manual_call(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("light", 5.0)
    board.fault("camera lost")
    assert out["light"].level is HIGH
    with pytest.raises(RelayError):
        board.turn_on("light", 1.0)
    board.reset_fault()
    clock.advance(3.0)
    board.turn_on("light", 1.0)
    assert out["light"].level is LOW


def test_reset_fault_fails_while_off_still_failing(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    out["siren"].fail_writes = True
    board.fault("test")
    with pytest.raises(RelayError, match="still failing"):
        board.reset_fault()


def test_all_off_attempts_every_channel_despite_errors(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("light", 5.0)
    board.turn_on("siren", 5.0)
    out["light"].fail_writes = True
    failed = board.all_off()
    assert failed == ["light"]
    assert out["siren"].level is HIGH
    assert board.fault_reason is not None
    assert board.is_on("light")  # state stays truthful: OFF was not confirmed


# ---- timeouts / no indefinite activation -----------------------------------


def test_duration_capped_by_max_on(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    deadline = board.turn_on("siren", 999.0)
    assert deadline == pytest.approx(clock.now + 5.0)


def test_timeout_turns_off(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("light", 3.0)
    clock.advance(2.9)
    assert board.check_timeouts() == []
    assert out["light"].level is LOW
    clock.advance(0.2)
    assert board.check_timeouts() == ["light"]
    assert out["light"].level is HIGH
    assert not board.is_on("light")


def test_repeated_on_does_not_extend_deadline(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    first = board.turn_on("light", 4.0)
    clock.advance(3.0)
    assert board.turn_on("light", 4.0) == first
    clock.advance(1.0)
    board.check_timeouts()
    assert out["light"].level is HIGH


def test_heartbeat_loss_turns_all_off(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock, heartbeat_timeout_s=1.0)
    board.open()
    board.turn_on("light", 10.0)
    board.turn_on("siren", 5.0)
    clock.advance(0.8)
    board.heartbeat()
    clock.advance(0.8)
    assert board.check_timeouts() == []
    clock.advance(0.5)
    assert sorted(board.check_timeouts()) == ["light", "siren"]
    assert all(o.level is HIGH for o in out.values())


def test_watchdog_thread_enforces_timeout_with_real_clock() -> None:
    board, out = make_board(time.monotonic)
    board.open()
    board.start_watchdog()
    try:
        board.turn_on("siren", 0.1)
        assert out["siren"].level is LOW
        deadline = time.monotonic() + 2.0
        while board.is_on("siren") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert out["siren"].level is HIGH
        assert board.health().ok
    finally:
        board.close()
    assert board.health().ok is False


# ---- anti-strobe --------------------------------------------------------------


def test_min_off_blocks_rapid_toggling(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_on("light", 1.0)
    board.turn_off("light")
    clock.advance(1.0)
    with pytest.raises(RelayError, match="anti-strobe"):
        board.turn_on("light", 1.0)
    assert out["light"].level is HIGH
    clock.advance(1.1)
    board.turn_on("light", 1.0)
    assert out["light"].level is LOW


def test_off_is_always_allowed(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    board.turn_off("light")
    board.turn_off("light")
    assert out["light"].level is HIGH


# ---- projector / siren wrappers -----------------------------------------------


def test_projector_and_siren_use_their_channels(clock) -> None:  # type: ignore[no-untyped-def]
    board, out = make_board(clock)
    board.open()
    projector, siren = Projector(board), Siren(board)
    projector.activate(2.0)
    assert projector.is_active and not siren.is_active
    assert out["light"].level is LOW and out["siren"].level is HIGH
    assert projector.remaining_s == pytest.approx(2.0)
    siren.activate(1.0)
    assert out["siren"].level is LOW
    siren.deactivate()
    projector.deactivate()
    assert all(o.level is HIGH for o in out.values())


def test_wrapper_requires_configured_channel(clock) -> None:  # type: ignore[no-untyped-def]
    board, _ = make_board(clock)
    with pytest.raises(ValueError):
        Projector(board, channel="nope")
