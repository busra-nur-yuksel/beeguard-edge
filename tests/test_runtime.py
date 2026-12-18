"""main.py / runtime wiring as a real process (mock + dry-run)."""

from __future__ import annotations

import json
import subprocess
import sys

from config import DEFAULT_CONFIG_PATH

from .conftest import ROOT

HW_LIBS = ("gpiozero", "lgpio", "adafruit_servokit", "board", "busio")


def _config_with_log_dir(tmp_path) -> str:  # type: ignore[no-untyped-def]
    text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    text = text.replace('directory = "logs"', f'directory = "{tmp_path.as_posix()}"')
    path = tmp_path / "test.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_main_runs_and_shuts_down(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = _config_with_log_dir(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "main.py"), "--config", cfg, "--duration", "0.5"],
        capture_output=True, text=True, timeout=60, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    events = [json.loads(l) for f in tmp_path.glob("*.jsonl") for l in f.read_text("utf-8").splitlines()]
    types = [e["type"] for e in events]
    assert types[0] == "startup" and types[-1] == "shutdown"
    assert events[0]["actuators_live"] is False and events[0]["deterrence_enabled"] is False


def test_main_self_check_still_works() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "main.py"), "--check"],
        capture_output=True, text=True, timeout=60, cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr


def test_main_rejects_bad_config(tmp_path) -> None:  # type: ignore[no-untyped-def]
    bad = tmp_path / "bad.toml"
    bad.write_text("[system]\nmode = 'live'\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "main.py"), "--config", str(bad)],
        capture_output=True, text=True, timeout=60, cwd=ROOT,
    )
    assert proc.returncode == 2 and "config error" in proc.stderr


def test_controller_stack_imports_no_hardware_libraries(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = _config_with_log_dir(tmp_path)
    code = (
        f"import sys; sys.path.insert(0, r'{ROOT}');"
        "from config import load_config; from core.runtime import build_controller;"
        f"c = build_controller(load_config(r'{cfg}')); c.run(max_duration_s=0.3);"
        f"bad = [m for m in {HW_LIBS!r} if m in sys.modules]; print(bad); sys.exit(1 if bad else 0)"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
