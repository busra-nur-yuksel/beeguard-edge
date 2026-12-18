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


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-physical"):
        return
    skip = pytest.mark.skip(reason="physical test: needs --run-physical and a supervised Pi")
    for item in items:
        if "physical" in item.keywords:
            item.add_marker(skip)
