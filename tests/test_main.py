"""main.py in-process (coverage of the CLI paths; subprocess runs are not measured)."""

from __future__ import annotations

import signal

import pytest

import main


@pytest.fixture
def overlay(tmp_path):  # type: ignore[no-untyped-def]
    path = tmp_path / "test.toml"
    path.write_text(
        f'[events]\ndirectory = "{tmp_path.as_posix()}"\n[persistence]\nenabled = false\n'
        f'[telemetry]\nstatus_file = "{(tmp_path / "status.json").as_posix()}"\n',
        encoding="utf-8",
    )
    return str(path)


@pytest.fixture(autouse=True)
def no_real_signal_handlers(monkeypatch):  # type: ignore[no-untyped-def]
    installed: dict = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: installed.__setitem__(sig, handler))
    return installed


def test_run_controller_for_a_short_time(overlay) -> None:  # type: ignore[no-untyped-def]
    assert main.main(["--config", overlay, "--duration", "0.3"]) == 0


def test_self_check(overlay) -> None:  # type: ignore[no-untyped-def]
    assert main.main(["--config", overlay, "--check"]) == 0
    assert main.main(["--config", overlay, "--check", "--no-home"]) == 0


@pytest.mark.parametrize("args", [["--source", "video"], ["--source", "images"], ["--source", "camera"]])
def test_invalid_cli_overrides_are_config_errors(overlay, args) -> None:  # type: ignore[no-untyped-def]
    assert main.main(["--config", overlay, *args]) == 2


def test_cli_overrides_reach_the_config(overlay, monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    seen = {}

    def fake_run(cfg, duration):  # type: ignore[no-untyped-def]
        seen["cfg"] = cfg
        return 0

    monkeypatch.setattr(main, "run_controller", fake_run)
    assert main.main(["--config", overlay, "--source", "images", "--images", str(tmp_path)]) == 0
    assert seen["cfg"].vision.source == "images" and seen["cfg"].vision.images.directory == str(tmp_path)
    assert main.main(["--config", overlay, "--source", "video", "--video", "clip.mp4"]) == 0
    assert seen["cfg"].vision.video.path == "clip.mp4"


def test_signal_handler_only_requests_stop(no_real_signal_handlers) -> None:  # type: ignore[no-untyped-def]
    calls = []
    main.install_signal_handlers(lambda: calls.append(1))
    no_real_signal_handlers[signal.SIGTERM](signal.SIGTERM, None)
    no_real_signal_handlers[signal.SIGINT](signal.SIGINT, None)
    assert calls == [1, 1]


def test_build_failure_is_reported(overlay, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hardware.interfaces import HardwareError

    monkeypatch.setattr(main, "build_controller", lambda *a, **k: (_ for _ in ()).throw(HardwareError("x")))
    assert main.main(["--config", overlay]) == 1


def test_startup_failure_is_reported(overlay, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from core.controller import Controller, StartupError

    monkeypatch.setattr(Controller, "start", lambda self: (_ for _ in ()).throw(StartupError("x")))
    assert main.main(["--config", overlay, "--duration", "0.2"]) == 1
