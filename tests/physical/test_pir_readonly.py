"""Opt-in, READ-ONLY physical test (only GPIO27 is read; no output is driven).

Run on the Pi only, under supervision:
    pytest tests/physical --run-physical -s
"""

from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.physical


def test_pir_reads_level_and_sees_motion() -> None:
    from hardware.real import GpioZeroInput, make_pin_factory

    pin = GpioZeroInput(27, pull_down=True, pin_factory=make_pin_factory("lgpio"))
    try:
        print("\nMove in front of the PIR within 30 s ...")
        seen_high = False
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and not seen_high:
            seen_high = pin.read()
            time.sleep(0.05)
        assert seen_high, "no HIGH level observed on GPIO27 within 30 s"
    finally:
        pin.close()
