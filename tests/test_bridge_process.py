"""Stage 5B: the real bridge process (CLI, abrupt termination, durable queue)."""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import bridge_main
from core.events import JsonlRecorder

from .conftest import ROOT

SECRET = "process-test-key-must-not-leak-42"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _overlay(tmp_path: Path, enabled: bool = True, creds: bool = True) -> Path:
    if creds:
        (tmp_path / "creds.json").write_text(json.dumps({"deviceId": "dev-1", "deviceKey": SECRET}), encoding="utf-8")
    port = _free_port()  # nothing listens here: every request fails like a network outage
    cfg = tmp_path / "bridge.toml"
    cfg.write_text(
        f'[events]\ndirectory = "{(tmp_path / "logs").as_posix()}"\n'
        f'[telemetry]\nstatus_file = "{(tmp_path / "status.json").as_posix()}"\n'
        f'[persistence]\nenabled = false\n'
        f'[bridge]\nenabled = {"true" if enabled else "false"}\n'
        f'backend_url = "http://127.0.0.1:{port}"\n'
        f'credentials_file = "{(tmp_path / "creds.json").as_posix()}"\n'
        f'queue_path = "{(tmp_path / "queue.sqlite3").as_posix()}"\n'
        f'request_timeout_s = 0.5\npoll_interval_s = 0.1\nheartbeat_interval_s = 0.5\n'
        f'assume_clock_synced_if_unknown = true\n',
        encoding="utf-8")
    return cfg


def _events(tmp_path: Path, n: int) -> None:
    rec = JsonlRecorder(tmp_path / "logs")
    for i in range(n):
        rec.record("target_confirmed", episode_id=f"a-test-{i}", label="wild_boar", confidence=0.9)
    rec.close()


def test_disabled_bridge_refuses_to_start(tmp_path) -> None:  # type: ignore[no-untyped-def]
    assert bridge_main.main(["--config", str(_overlay(tmp_path, enabled=False))]) == 2


def test_missing_credentials_fail_without_leaking(tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
    assert bridge_main.main(["--config", str(_overlay(tmp_path, creds=False))]) == 1
    assert "credentials" in caplog.text and SECRET not in caplog.text


def test_outage_then_abrupt_kill_keeps_the_queue_intact(tmp_path) -> None:  # type: ignore[no-untyped-def]
    cfg = _overlay(tmp_path)
    _events(tmp_path, 25)
    proc = subprocess.Popen([sys.executable, str(ROOT / "bridge_main.py"), "--config", str(cfg)],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    db = tmp_path / "queue.sqlite3"
    end = time.monotonic() + 30
    count = 0
    while time.monotonic() < end:
        try:
            with sqlite3.connect(db) as c:
                count = c.execute("SELECT count(*) FROM ops").fetchone()[0]
        except sqlite3.Error:
            count = 0
        if count == 25:
            break
        time.sleep(0.1)
    time.sleep(0.5)  # a few delivery attempts against the dead backend
    proc.kill()  # abrupt: no cleanup, like a power cut of the process
    _, err = proc.communicate(timeout=20)
    assert count == 25, err
    with sqlite3.connect(db) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("SELECT count(*) FROM ops").fetchone()[0] == 25
        position = json.loads(c.execute("SELECT value FROM kv WHERE key='reader_position'").fetchone()[0])
    assert position["offset"] > 0
    assert SECRET not in err
    # restart: nothing is read twice (the position was committed with the operations)
    proc2 = subprocess.run([sys.executable, str(ROOT / "bridge_main.py"), "--config", str(cfg), "--duration", "1"],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert proc2.returncode == 0, proc2.stderr
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT count(*) FROM ops").fetchone()[0] == 25
    assert SECRET not in proc2.stderr
