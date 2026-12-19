from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tomllib  # noqa: E402

from config import DEFAULT_CONFIG_PATH, BeeGuardConfig, parse_config  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def close_leaked_relay_boards(monkeypatch):  # type: ignore[no-untyped-def]
    """Close relay boards a test left open (outputs OFF, watchdog thread stopped).

    Many unit tests build hardware without closing it. Each leaked board keeps a
    'relay-watchdog' thread waking every 0.1 s; 64 of them had accumulated by the
    timing tests and competed for the GIL, distorting loop measurements.
    Production code closes the board in Controller.shutdown / Hardware.close.
    """
    from hardware.relay import RelayBoard

    started: list[RelayBoard] = []
    original = RelayBoard.start_watchdog

    def tracking_start(self):  # type: ignore[no-untyped-def]
        started.append(self)
        original(self)

    monkeypatch.setattr(RelayBoard, "start_watchdog", tracking_start)
    yield
    for board in started:
        watchdog = board._watchdog  # noqa: SLF001
        if watchdog is not None and watchdog.is_alive():
            try:
                board.close()
            except Exception:  # a test may have broken the backend on purpose
                board.stop_watchdog()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def default_raw() -> dict[str, Any]:
    with DEFAULT_CONFIG_PATH.open("rb") as fh:
        return tomllib.load(fh)


@pytest.fixture
def raw_config() -> dict[str, Any]:
    return default_raw()


@pytest.fixture
def cfg() -> BeeGuardConfig:
    return parse_config(default_raw())


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-physical",
        action="store_true",
        default=False,
        help="run opt-in tests against REAL hardware (user supervision required)",
    )
    parser.addoption(
        "--run-backend",
        action="store_true",
        default=False,
        help="run opt-in end-to-end tests against the local Docker backend (E:\beeguard)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_physical = pytest.mark.skip(reason="physical test: needs --run-physical and a supervised Pi")
    skip_backend = pytest.mark.skip(reason="end-to-end test: needs --run-backend and the local Docker backend")
    for item in items:
        if "physical" in item.keywords and not config.getoption("--run-physical"):
            item.add_marker(skip_physical)
        if "backend" in item.keywords and not config.getoption("--run-backend"):
            item.add_marker(skip_backend)
