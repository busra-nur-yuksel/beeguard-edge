"""Infrastructure fixes: event log limits (O4), telemetry schema/outbox (O10),
systemd notify (K1), overlay removal (D3), backend error wrapping (O1),
resource release (D4), vision worker startup/probe/stall/stop (Y6, Y7, O8)."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from config import ConfigError, deep_merge, load_config
from core.events import BOOT_ID, JsonlRecorder
from core.sdnotify import SystemdNotifier
from core.telemetry import SCHEMA, TelemetryOutbox
from hardware import real
from hardware.interfaces import HardwareError
from vision.camera import CameraError, MockFrameSource
from vision.detector import ScriptedDetector
from vision.worker import VisionWorker

from .conftest import ROOT
from .helpers import BOAR, Harness
from .sim_world import Body, WorldSim

SCHEMA_FILE = ROOT / "docs" / "telemetry" / "status.schema.json"


# ---- O4: event log ---------------------------------------------------------------------------


def read_events(directory: Path) -> list[dict]:
    out = []
    for f in sorted(directory.glob("events-*.jsonl")):
        out += [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    return out


def test_events_carry_seq_run_and_boot_id(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path)
    for i in range(5):
        rec.record("x", i=i)
    rec.close()
    events = read_events(tmp_path)
    assert [e["seq"] for e in events] == [1, 2, 3, 4, 5]
    assert {e["run_id"] for e in events} == {rec.run_id} and events[0]["boot_id"] == BOOT_ID


def test_log_rotates_by_size(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path, max_file_mb=0.01, max_total_mb=10.0)  # ~10 kB files
    for i in range(400):
        rec.record("tick", payload="x" * 100, i=i)
    rec.close()
    files = sorted(tmp_path.glob("events-*.jsonl"))
    assert len(files) > 2 and rec.rotations >= 2
    assert all(f.stat().st_size < 0.01 * 2**20 + 400 for f in files)
    assert len(read_events(tmp_path)) == 400  # nothing lost by rotating


def test_log_total_size_is_bounded(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path, max_file_mb=0.005, max_total_mb=0.02)
    for i in range(2000):
        rec.record("tick", payload="y" * 100, i=i)
    rec.close()
    total = sum(f.stat().st_size for f in tmp_path.glob("events-*.jsonl"))
    assert total <= 0.02 * 2**20 + 0.005 * 2**20 and rec.deleted_files > 0


def test_old_logs_are_deleted(tmp_path) -> None:  # type: ignore[no-untyped-def]
    old = tmp_path / "events-20200101.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    past = time.time() - 40 * 86400
    os.utime(old, (past, past))
    keep = tmp_path / "notes.txt"
    keep.write_text("not a log", encoding="utf-8")
    rec = JsonlRecorder(tmp_path, retention_days=30)
    rec.close()
    assert not old.exists() and keep.exists()


# ---- O10: telemetry -------------------------------------------------------------------------------


def _check(value, schema, path="$"):  # type: ignore[no-untyped-def]
    """Tiny JSON-Schema subset validator (type, const, enum, required, properties, items)."""
    types_map = {"object": dict, "array": list, "string": str, "boolean": bool,
                 "integer": int, "number": (int, float), "null": type(None)}
    if "const" in schema:
        assert value == schema["const"], path
    if "enum" in schema:
        assert value in schema["enum"], path
    if "type" in schema:
        allowed = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = any(isinstance(value, types_map[t]) and not (t in ("integer", "number") and isinstance(value, bool))
                 for t in allowed)
        assert ok, f"{path}: {value!r} is not {allowed}"
    if isinstance(value, dict):
        for key in schema.get("required", []):
            assert key in value, f"{path}.{key} missing"
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                _check(value[key], sub, f"{path}.{key}")
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            for key, v in value.items():
                if key not in schema.get("properties", {}):
                    _check(v, extra, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            _check(v, schema["items"], f"{path}[{i}]")


def test_status_matches_published_json_schema(clock) -> None:  # type: ignore[no-untyped-def]
    schema = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert schema["$id"] == SCHEMA
    h = Harness(clock)
    _check(h.ctrl.status(), schema)  # IDLE
    sim = WorldSim(h)
    sim.add(Body(BOAR, az=4.0, el=0.0))
    h.motion()
    sim.run(4.0)
    statuses = h.rec.of_type("status")
    assert statuses
    for e in statuses:
        _check(e.data, schema)
    assert statuses[-1].data["device_id"] == "beeguard-prototype"
    assert [e.data["seq"] for e in statuses] == sorted(e.data["seq"] for e in statuses)


def test_outbox_is_bounded_and_drops_oldest() -> None:
    box = TelemetryOutbox(maxlen=3)
    for i in range(5):
        box.publish({"i": i})
    assert len(box) == 3 and box.dropped == 2
    items = box.drain()
    assert [m["i"] for m in items] == [2, 3, 4] and [m["seq"] for m in items] == [3, 4, 5]
    assert box.drain() == []


def test_controller_feeds_outbox(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    sim = WorldSim(h)
    sim.add(Body(BOAR, az=2.0, el=0.0))
    h.motion()
    sim.run(3.0)
    assert len(h.ctrl.outbox) >= 2


# ---- K1: systemd notify ------------------------------------------------------------------------------


def test_notifier_is_noop_without_socket() -> None:
    n = SystemdNotifier(env={})
    assert not n.enabled
    n.ready()
    n.watchdog()
    assert n.sent == 0


def test_notifier_messages_and_rate_limit(clock) -> None:  # type: ignore[no-untyped-def]
    sent: list[str] = []
    n = SystemdNotifier(env={"WATCHDOG_USEC": "3000000"}, sender=sent.append, clock=clock)
    assert n.watchdog_interval_s == 3.0
    n.ready()
    for _ in range(10):
        n.watchdog()
        clock.advance(0.1)
    clock.advance(1.0)
    n.watchdog()
    n.stopping()
    assert sent == ["READY=1", "WATCHDOG=1", "WATCHDOG=1", "STOPPING=1"]


def test_controller_run_notifies_systemd() -> None:
    from core.controller import Controller
    from core.events import MemoryRecorder
    from hardware.factory import build_hardware

    from .helpers import FakeVision, sim_cfg

    cfg = sim_cfg()
    sent: list[str] = []
    ctrl = Controller(cfg, build_hardware(cfg), FakeVision(time.monotonic), MemoryRecorder(),
                      notifier=SystemdNotifier(env={"WATCHDOG_USEC": "300000"}, sender=sent.append))
    ctrl.run(max_duration_s=0.5)
    assert sent[0] == "READY=1" and sent[-1] == "STOPPING=1"
    assert sent.count("WATCHDOG=1") >= 3


def test_hung_tick_stops_watchdog_pings() -> None:
    from core.controller import Controller
    from core.events import MemoryRecorder
    from hardware.factory import build_hardware

    from .helpers import FakeVision, sim_cfg

    cfg = sim_cfg()
    sent: list[str] = []
    ctrl = Controller(cfg, build_hardware(cfg), FakeVision(time.monotonic), MemoryRecorder(),
                      notifier=SystemdNotifier(env={"WATCHDOG_USEC": "150000"}, sender=sent.append))
    release = threading.Event()
    original = ctrl.tick
    hang = {"on": False}

    def tick() -> None:
        if hang["on"]:
            release.wait(3)
        original()

    ctrl.tick = tick  # type: ignore[method-assign]
    t = threading.Thread(target=ctrl.run, daemon=True)
    t.start()
    time.sleep(0.4)
    hang["on"] = True
    time.sleep(0.2)
    before = sent.count("WATCHDOG=1")
    time.sleep(0.6)
    assert sent.count("WATCHDOG=1") == before  # systemd would now kill the process
    hang["on"] = False
    release.set()
    ctrl.request_stop()
    t.join(5)


def test_deploy_files_present() -> None:
    service = (ROOT / "deploy" / "systemd" / "beeguard.service").read_text(encoding="utf-8")
    for key in ("Type=notify", "WatchdogSec=", "ExecStopPost=", "relays-off.sh", "Restart=on-failure"):
        assert key in service
    script = (ROOT / "deploy" / "relays-off.sh").read_text(encoding="utf-8")
    assert "pinctrl set" in script and "17" in script and "22" in script
    assert "gpio=17,22=op,dh" in (ROOT / "deploy" / "boot" / "config.txt.snippet").read_text(encoding="utf-8")


# ---- D3: overlay key removal ---------------------------------------------------------------------


def test_overlay_can_remove_inherited_keys(tmp_path) -> None:  # type: ignore[no-untyped-def]
    overlay = tmp_path / "no_hedgehog.toml"
    overlay.write_text('[deterrence.species]\n_remove = ["hedgehog"]\n', encoding="utf-8")
    cfg = load_config(ROOT / "configs" / "wildlife.toml", overlay)
    assert "hedgehog" not in cfg.deterrence.species and "bear" in cfg.deterrence.species


def test_overlay_remove_must_be_list() -> None:
    with pytest.raises(ConfigError, match="_remove"):
        deep_merge({"a": 1}, {"_remove": "a"})


# ---- O1 / D4: real backend robustness ---------------------------------------------------------------


def test_pca9685_wraps_unexpected_errors(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    class Servo:
        def set_pulse_width_range(self, lo: int, hi: int) -> None:
            pass

        @property
        def angle(self):  # type: ignore[no-untyped-def]
            return None

        @angle.setter
        def angle(self, value) -> None:  # type: ignore[no-untyped-def]
            raise RuntimeError("I2C bus locked")  # not OSError/ValueError

    class Kit:
        def __init__(self, channels, address, frequency):  # type: ignore[no-untyped-def]
            self.servo = [Servo() for _ in range(channels)]

    monkeypatch.setitem(sys.modules, "adafruit_servokit", types.SimpleNamespace(ServoKit=Kit))
    drv = real.Pca9685ServoDriver(0x40, 50)
    with pytest.raises(HardwareError, match="I2C bus locked"):
        drv.set_angle(0, 90.0)


def test_servo_fault_latched_for_unexpected_driver_errors(clock) -> None:  # type: ignore[no-untyped-def]
    h = Harness(clock)
    driver = h.hw.pan_tilt._driver  # type: ignore[attr-defined]  # noqa: SLF001
    driver.fail_writes = True  # mock raises HardwareError (real backend now wraps everything)
    h.hw.pan_tilt.pan.set_target(5.0)
    h.tick()
    assert h.hw.pan_tilt.fault_reason is not None
    assert h.ctrl.request_reset() is False


def test_pin_factory_closed_with_hardware(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from hardware.factory import build_hardware

    from .helpers import sim_cfg
    from .test_factory import _patch_real

    _patch_real(monkeypatch)
    closed = []
    monkeypatch.setattr(real, "make_pin_factory", lambda name: types.SimpleNamespace(close=lambda: closed.append(1)))
    hw = build_hardware(sim_cfg(system={"mode": "real", "dry_run": True}))
    hw.open()
    hw.close()
    assert closed == [1] and hw.pin_factory is None


# ---- Y6 / Y7 / O8: vision worker -----------------------------------------------------------------------


def test_worker_opens_source_at_start_and_reports_failure() -> None:
    class Broken(MockFrameSource):
        def open(self) -> None:
            raise CameraError("no camera detected")

    worker = VisionWorker(Broken(), ScriptedDetector())
    with pytest.raises(CameraError):
        worker.start()
    assert not worker.health().ok


def test_controller_faults_when_camera_cannot_start(clock) -> None:  # type: ignore[no-untyped-def]
    from core.controller import Controller, State

    from .helpers import FakeVision

    class BrokenVision(FakeVision):
        def start(self) -> None:
            raise CameraError("frame start timeout")

    h = Harness(clock, start=False)
    ctrl = Controller(h.cfg, h.hw, BrokenVision(clock), h.rec, clock=clock)
    ctrl.start()
    assert ctrl.state is State.FAULT and "vision start failed" in (ctrl.fault_reason or "")
    assert h.outputs_off()


def test_idle_probe_detects_dead_camera() -> None:
    source = MockFrameSource()
    worker = VisionWorker(source, ScriptedDetector(), idle_probe_s=0.05, stall_timeout_s=5.0)
    worker.start()
    try:
        time.sleep(0.3)
        assert worker.health().ok and worker.health().details["last_frame_age_s"] is not None
        source.fail_reads = True
        deadline = time.monotonic() + 3
        while worker.health().ok and time.monotonic() < deadline:
            time.sleep(0.02)
        assert worker.health().summary == "camera probe failing"
    finally:
        worker.stop()


def test_stalled_step_is_reported() -> None:
    detector = ScriptedDetector([[]])
    detector.block.clear()
    worker = VisionWorker(MockFrameSource(), detector, stall_timeout_s=0.2)
    worker.start()
    worker.set_active(True)
    try:
        deadline = time.monotonic() + 3
        while worker.health().ok and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "stalled" in worker.health().summary
    finally:
        detector.block.set()
        worker.stop()


def test_stop_does_not_close_source_under_hung_thread() -> None:
    closed = []

    class Source(MockFrameSource):
        def close(self) -> None:
            closed.append(1)
            super().close()

    detector = ScriptedDetector([[]])
    detector.block.clear()
    worker = VisionWorker(Source(), detector)
    worker.start()
    worker.set_active(True)
    time.sleep(0.1)
    worker.stop(timeout_s=0.2)
    assert closed == []  # hung thread is still inside detect()
    detector.block.set()
