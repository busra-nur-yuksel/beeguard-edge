"""End-to-end (Stage 5C): simulated controller + cloud bridge + REAL local backend.

Opt-in: ``python -m pytest tests/e2e --run-backend``. Needs the platform's Docker
stack (``E:\\beeguard``: ``docker compose up -d``) seeded with
``scripts.seed_dev --credentials-out`` (simulator/devices.json; demo, neighbour
~2.5 km and far >5 km users). Controller and bridge run as SEPARATE processes,
exactly as on the device; everything physical is mocked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ..conftest import ROOT

httpx = pytest.importorskip("httpx")

pytestmark = pytest.mark.backend

BACKEND = os.environ.get("BEEGUARD_BACKEND_URL", "http://localhost:8000")
DEVICES = Path(os.environ.get("BEEGUARD_DEVICES_JSON", r"E:\beeguard\simulator\devices.json"))
PASSWORD = os.environ.get("BEEGUARD_DEMO_PASSWORD", "BeeGuard123")  # seed_dev development password
API = BACKEND + "/api/v1"


def login(email: str) -> dict[str, str]:
    r = httpx.post(f"{API}/auth/login", json={"email": email, "password": PASSWORD}, timeout=10)
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["accessToken"]}


class Run:
    """One isolated controller + bridge pair (own logs, status file, queue)."""

    def __init__(self, tmp: Path, device: str = "SIM-DEMO-1", extra: str = "") -> None:
        self.tmp = tmp
        self.media_dir = tmp / "media"
        devices = json.loads(DEVICES.read_text(encoding="utf-8"))["devices"]
        dev = next(d for d in devices if d["name"] == device)
        self.device_id = dev["deviceId"]
        creds = tmp / "creds.json"
        creds.write_text(json.dumps({"deviceId": dev["deviceId"], "deviceKey": dev["deviceKey"]}), encoding="utf-8")
        self.cfg = tmp / "e2e.toml"
        self.cfg.write_text(
            f'[events]\ndirectory = "{(tmp / "logs").as_posix()}"\n'
            f'[telemetry]\nstatus_file = "{(tmp / "status.json").as_posix()}"\n'
            f'[persistence]\nstate_file = "{(tmp / "state.json").as_posix()}"\n'
            f'[bridge]\ncredentials_file = "{creds.as_posix()}"\n'
            f'queue_path = "{(tmp / "queue.sqlite3").as_posix()}"\nbackend_url = "{BACKEND}"\n'
            f'heartbeat_interval_s = 5.0\nstatus_stale_s = 12.0\n'
            f'[media]\ndirectory = "{self.media_dir.as_posix()}"\npre_s = 3.0\npost_s = 4.0\nmax_s = 20.0\n'
            f'min_interval_s = 0.0\nmin_free_disk_mb = 300\n' + extra,
            encoding="utf-8")
        self.started = datetime.now(timezone.utc)
        self.bridge: subprocess.Popen[str] | None = None

    def args(self) -> list[str]:
        return ["--config", "configs/sim_bridge.toml", "--config", str(self.cfg)]

    def start_bridge(self, duration: float = 120) -> None:
        self.bridge = subprocess.Popen([sys.executable, "bridge_main.py", *self.args(), "--duration", str(duration)],
                                       cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def simulate(self, scenario: str, duration: float) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run([sys.executable, "tools/simulate.py", *self.args(), "--scenario", scenario,
                               "--duration", str(duration)], cwd=ROOT, capture_output=True, text=True,
                              timeout=duration + 60)
        assert proc.returncode == 0, proc.stderr[-2000:]
        return proc

    def stop(self) -> str:
        if self.bridge is None:
            return ""
        self.bridge.terminate()
        try:
            _, err = self.bridge.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            self.bridge.kill()
            _, err = self.bridge.communicate()
        return err


def wait_for(fn, timeout: float = 40.0, every: float = 1.0):  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = fn()
        if last:
            return last
        time.sleep(every)
    raise AssertionError(f"condition not reached; last value: {last!r}")


def new_threats(headers: dict[str, str], since: datetime) -> list[dict]:  # type: ignore[type-arg]
    items = httpx.get(f"{API}/threats", params={"pageSize": 20}, headers=headers, timeout=10).json()["items"]
    return [t for t in items if datetime.fromisoformat(t["detectedAt"].replace("Z", "+00:00")) >= since]


def new_notifications(headers: dict[str, str], since: datetime, type_: str | None = None) -> list[dict]:  # type: ignore[type-arg]
    items = httpx.get(f"{API}/notifications", params={"pageSize": 50}, headers=headers, timeout=10).json()["items"]
    out = [n for n in items if datetime.fromisoformat(n["createdAt"].replace("Z", "+00:00")) >= since]
    return [n for n in out if type_ is None or n["type"] == type_]


def device(headers: dict[str, str], device_id: str) -> dict:  # type: ignore[type-arg]
    return httpx.get(f"{API}/devices/{device_id}", headers=headers, timeout=10).json()  # type: ignore[no-any-return]


def apiary_status(headers: dict[str, str], device_id: str) -> str:
    apiary_id = device(headers, device_id)["apiaryId"]
    return httpx.get(f"{API}/apiaries/{apiary_id}", headers=headers, timeout=10).json()["securityStatus"]  # type: ignore[no-any-return]


@pytest.fixture(scope="module")
def users():  # type: ignore[no-untyped-def]
    try:
        httpx.get(f"{API}/health", timeout=3).raise_for_status()
    except Exception as exc:  # pragma: no cover - environment
        pytest.skip(f"backend not reachable at {BACKEND}: {exc}")
    if not DEVICES.is_file():
        pytest.skip(f"{DEVICES} missing (run scripts.seed_dev --credentials-out)")
    return {"demo": login("demo@beeguard.dev"), "komsu": login("komsu@beeguard.dev"), "uzak": login("uzak@beeguard.dev")}


def test_animal_threat_reaches_owner_and_neighbour(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge()
    try:
        run.simulate("bear", 26)
        threat = wait_for(lambda: [t for t in new_threats(users["demo"], run.started) if t["status"] != "active"])[0]
        assert threat["animalClass"] == "bear" and threat["animalDisplayName"] == "Ayı"
        assert threat["severity"] == "critical" and threat["isSimulated"] is True
        detail = httpx.get(f"{API}/threats/{threat['id']}", headers=users["demo"], timeout=10).json()
        assert detail["deterrenceApplied"] is True and detail["deterrenceMethod"] == "light_sound"
        assert detail["deterrenceResult"] in ("still_detected", "no_longer_visible")
        assert new_notifications(users["demo"], run.started, "direct_threat")
        wait_for(lambda: new_notifications(users["komsu"], run.started, "collective_threat"))
        assert new_notifications(users["uzak"], run.started) == []  # beyond 5 km
        d = device(users["demo"], run.device_id)
        assert d["connectionStatus"] == "online" and d["firmwareVersion"].startswith("beeguard-firmware")
    finally:
        err = run.stop()
    assert "deviceKey" not in err


def test_human_only_notifies_the_owner_and_is_never_a_threat(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    # Stage 5E: the simulation profile enables human media explicitly; this test keeps
    # checking the privacy default (no transfer) by switching it off again.
    run = Run(tmp_path, extra="[human_safety]\nshare_images = false\n")
    run.start_bridge()
    try:
        run.simulate("human", 24)
        own = wait_for(lambda: new_notifications(users["demo"], run.started, "human_detected"))
        assert len(own) == 1 and own[0]["deviceId"] == run.device_id
        assert new_threats(users["demo"], run.started) == []
        assert new_notifications(users["komsu"], run.started) == []  # no collective alert for people
        listed = httpx.get(f"{API}/human-detections", headers=users["demo"], timeout=10).json()
        assert listed and listed[0]["hasImage"] is False  # image sharing is off
    finally:
        run.stop()


def test_animal_with_a_human_is_tracked_but_not_deterred(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge()
    try:
        run.simulate("human_and_boar", 26)
        threat = wait_for(lambda: [t for t in new_threats(users["demo"], run.started) if t["status"] != "active"])[0]
        detail = httpx.get(f"{API}/threats/{threat['id']}", headers=users["demo"], timeout=10).json()
        # outputs are not verified safe with a human present (Stage 6) -> none switched on
        assert detail["animalClass"] == "wild_boar" and detail["deterrenceApplied"] is False
        assert detail["deterrenceResult"] == "not_applied"
        assert wait_for(lambda: new_notifications(users["demo"], run.started, "human_detected"))
    finally:
        run.stop()


def test_human_during_deterrence_switches_the_outputs_off(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge()
    try:
        run.simulate("human_during_deterrence", 26)
        threat = wait_for(lambda: [t for t in new_threats(users["demo"], run.started) if t["status"] != "active"])[0]
        detail = httpx.get(f"{API}/threats/{threat['id']}", headers=users["demo"], timeout=10).json()
        assert detail["deterrenceApplied"] is True
        assert detail["deterrenceResult"] == "unknown"  # ended for human safety: no success claimed
        human = wait_for(lambda: new_notifications(users["demo"], run.started, "human_detected"))[0]
        assert "caydırma" in human["message"]  # flagged as seen during a deterrence
    finally:
        run.stop()
    events = [json.loads(line) for p in (tmp_path / "logs").glob("events-*.jsonl")
              for line in p.read_text(encoding="utf-8").splitlines()]
    stopped = {e["output"] for e in events if e["type"] == "deterrence_output_stopped"}
    assert "light" in stopped  # the projector was still on; the 3 s siren may have ended on plan


def test_camera_fault_is_never_shown_as_safe(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge()
    try:
        run.simulate("camera_stall", 30)  # inference hangs -> health check -> FAULT
        wait_for(lambda: device(users["demo"], run.device_id)["detectionStatus"] == "error", timeout=30)
        assert apiary_status(users["demo"], run.device_id) != "safe"
    finally:
        run.stop()


def test_idle_healthy_device_is_safe_and_stopped_controller_is_not(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge()
    try:
        sim = subprocess.Popen([sys.executable, "tools/simulate.py", *run.args(), "--scenario", "idle",
                                "--duration", "40"], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # the first snapshot precedes the first health check (camera "unknown" = not yet verified)
            wait_for(lambda: (lambda d: d["detectionStatus"] == "running" and d["cameraStatus"] == "online")(
                device(users["demo"], run.device_id)), timeout=30)
            ss = device(users["demo"], run.device_id)["systemStatus"]  # Stage 5D
            assert ss["controllerRunning"] is True and ss["state"] == "IDLE" and ss["simulated"] is True
            assert ss["servo"]["positionSource"] == "commanded" and ss["humanSafetyActive"] is False
            assert ss["outputs"] == {"light": False, "siren": False} and ss["cameraHealthy"] is True
        finally:
            sim.kill()  # abrupt stop: no SHUTDOWN snapshot -> the status file goes stale
            sim.wait(10)
        wait_for(lambda: device(users["demo"], run.device_id)["detectionStatus"] == "error", timeout=40)
        assert apiary_status(users["demo"], run.device_id) != "safe"
        assert device(users["demo"], run.device_id)["systemStatus"]["controllerRunning"] is False
    finally:
        run.stop()


def test_network_outage_delivers_later_with_the_original_time(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.simulate("boar", 24)  # no bridge running: the "network" is down
    assert new_threats(users["demo"], run.started) == []
    first_event = min(json.loads(line)["wall"] for p in (tmp_path / "logs").glob("events-*.jsonl")
                      for line in p.read_text(encoding="utf-8").splitlines()
                      if '"target_confirmed"' in line)
    run.start_bridge()
    try:
        threat = wait_for(lambda: new_threats(users["demo"], run.started))[0]
        detected = datetime.fromisoformat(threat["detectedAt"].replace("Z", "+00:00"))
        recorded = datetime.fromisoformat(first_event.replace("Z", "+00:00"))
        assert abs((detected - recorded).total_seconds()) < 1.0  # original detection time, not delivery time
    finally:
        run.stop()


def test_simulated_camera_stream_plays_through_the_backend_proxy(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    """The platform's simulator publishes a "SİMÜLASYON" test pattern (real camera: Stage 6+)."""
    import shutil

    ffmpeg_dir = os.environ.get("BEEGUARD_FFMPEG_DIR", "")
    env = {**os.environ, "PATH": ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")} if ffmpeg_dir else None
    if shutil.which("ffmpeg", path=(env or os.environ).get("PATH")) is None:
        pytest.skip("ffmpeg not found (set BEEGUARD_FFMPEG_DIR)")
    sim_dir = DEVICES.parent
    python = sim_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin") / "python"
    proc = subprocess.Popen([str(python if python.exists() else sys.executable), "simulator.py", "--device",
                             "SIM-DEMO-1", "stream", "--seconds", "40"], cwd=sim_dir, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        dev = next(d for d in httpx.get(f"{API}/devices", headers=users["demo"], timeout=10).json()
                   if d["serialNumber"] == "SIM-DEMO-1")
        cam = httpx.get(f"{API}/apiaries/{dev['apiaryId']}/cameras", headers=users["demo"], timeout=10).json()[0]
        session = httpx.post(f"{API}/cameras/{cam['id']}/stream-session", headers=users["demo"], timeout=10).json()
        assert session["protocol"] == "hls" and session["isSimulated"] is True
        url = session["playbackUrl"]
        playlist = wait_for(lambda: (lambda r: r if r.status_code == 200 and "#EXTM3U" in r.text else None)(
            httpx.get(url, timeout=10)), timeout=30)
        base = url.rsplit("/", 1)[0]
        media_name = next(line for line in playlist.text.splitlines() if line and not line.startswith("#"))
        media = wait_for(lambda: (lambda r: r if ".ts" in r.text or ".mp4" in r.text else None)(
            httpx.get(f"{base}/{media_name}", timeout=10)), timeout=30)
        segment = next(line for line in reversed(media.text.splitlines()) if line and not line.startswith("#"))
        seg = httpx.get(f"{base}/{segment}", timeout=10)
        assert seg.status_code == 200 and len(seg.content) > 1000
    finally:
        proc.terminate()
        proc.wait(20)
