from __future__ import annotations

import pytest

from hardware.interfaces import HardwareError
from hardware.mock import MockDigitalInput
from hardware.pir import PirSensor


def make_pir(clock, *, level: bool = False, warmup_s: float = 0.0, interval: float = 10.0):  # type: ignore[no-untyped-def]
    pin = MockDigitalInput(27, level)
    pir = PirSensor(
        "pir_main",
        pin,
        debounce_s=0.05,
        min_event_interval_s=interval,
        warmup_s=warmup_s,
        stuck_active_warn_s=60.0,
        clock=clock,
    )
    pir.open()
    return pir, pin


def pulse(pir, pin, clock, high_s: float = 1.0):  # type: ignore[no-untyped-def]
    """Simulate a debounced HIGH pulse; return the events produced."""
    events = []
    pin.set_level(True)
    for _ in range(int(high_s / 0.05) + 1):
        e = pir.poll()
        if e:
            events.append(e)
        clock.advance(0.05)
    pin.set_level(False)
    for _ in range(3):
        pir.poll()
        clock.advance(0.05)
    return events


def test_rising_edge_produces_one_event(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock)
    events = pulse(pir, pin, clock)
    assert len(events) == 1
    assert events[0].source == "pir_main"
    assert pir.event_count == 1
    assert not pir.active


def test_glitch_shorter_than_debounce_is_ignored(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock)
    pin.set_level(True)
    assert pir.poll() is None
    clock.advance(0.02)
    pin.set_level(False)
    assert pir.poll() is None
    clock.advance(0.1)
    assert pir.poll() is None
    assert pir.event_count == 0


def test_retriggers_within_interval_are_coalesced(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock, interval=10.0)
    assert len(pulse(pir, pin, clock)) == 1
    clock.advance(1.0)
    assert pulse(pir, pin, clock) == []
    clock.advance(1.0)
    assert pulse(pir, pin, clock) == []
    clock.advance(10.0)
    events = pulse(pir, pin, clock)
    assert len(events) == 1
    assert events[0].coalesced_before == 2


def test_initial_high_is_not_an_event(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock, level=True)
    for _ in range(10):
        assert pir.poll() is None
        clock.advance(0.05)
    assert pir.active


def test_warmup_ignores_edges(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock, warmup_s=5.0)
    assert pulse(pir, pin, clock) == []
    clock.advance(5.0)
    assert len(pulse(pir, pin, clock)) == 1


def test_stuck_high_reported_unhealthy(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock)
    pin.set_level(True)
    pir.poll()
    clock.advance(0.1)
    pir.poll()
    assert pir.health().ok
    clock.advance(61.0)
    status = pir.health()
    assert not status.ok and "HIGH" in status.summary


def test_read_error_propagates_and_marks_unhealthy(clock) -> None:  # type: ignore[no-untyped-def]
    pir, pin = make_pir(clock)
    pin.fail_reads = True
    with pytest.raises(HardwareError):
        pir.poll()
    assert not pir.health().ok
    pin.fail_reads = False
    pir.poll()
    assert pir.health().ok


def test_poll_requires_open(clock) -> None:  # type: ignore[no-untyped-def]
    pir = PirSensor("p", MockDigitalInput(27), clock=clock)
    with pytest.raises(HardwareError, match="not opened"):
        pir.poll()
