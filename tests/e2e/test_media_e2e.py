"""End-to-end (Stage 5E): event photos/videos from the simulated controller to the
REAL local backend and back out through the owner-only media API.

Opt-in like the other e2e tests: ``python -m pytest tests/e2e --run-backend``.
Frames are synthetic (stamped "BEEGUARD SIMULASYON"); ffmpeg comes from
imageio-ffmpeg. Nothing physical is used.
"""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from media.mp4 import mp4_duration_s

from ..conftest import ROOT
from .test_backend_e2e import API, Run, new_notifications, new_threats, users, wait_for  # noqa: F401

httpx = pytest.importorskip("httpx")
pytest.importorskip("imageio_ffmpeg")

pytestmark = pytest.mark.backend


def media_of(headers, path: str):  # type: ignore[no-untyped-def]
    return httpx.get(f"{API}/{path}", headers=headers, timeout=10).json()


def fetch(headers, item):  # type: ignore[no-untyped-def]
    access = httpx.post(f"{API}/media/{item['id']}/access", headers=headers, timeout=10)
    assert access.status_code == 200, access.text
    return httpx.get(access.json()["url"], timeout=30)


def ready(headers, path: str, kinds=("photo", "video")):  # type: ignore[no-untyped-def]
    def check():  # type: ignore[no-untyped-def]
        items = media_of(headers, path)
        got = sorted(i["kind"] for i in items if i["status"] == "ready")
        return items if got == sorted(kinds) else None
    return wait_for(check, timeout=60, every=2)


def threat_of(run: Run, headers):  # type: ignore[no-untyped-def]
    return wait_for(lambda: new_threats(headers, run.started))[0]


def test_bear_photo_and_video_reach_the_owner(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge(150)
    try:
        run.simulate("bear", 26)
        threat = threat_of(run, users["demo"])
        items = ready(users["demo"], f"threats/{threat['id']}/media-items")
        photo = next(i for i in items if i["kind"] == "photo")
        video = next(i for i in items if i["kind"] == "video")
        assert photo["isSimulated"] and video["isSimulated"]
        jpeg = fetch(users["demo"], photo)
        assert jpeg.status_code == 200 and jpeg.content[:3] == b"\xff\xd8\xff" and jpeg.content[-2:] == b"\xff\xd9"
        clip = fetch(users["demo"], video)
        duration = mp4_duration_s(clip.content)
        assert clip.headers["content-type"] == "video/mp4" and duration is not None
        assert 5.0 <= duration <= 20.5 and abs(duration - video["durationS"]) < 0.5
        access = httpx.post(f"{API}/media/{video['id']}/access", headers=users["demo"], timeout=10).json()
        part = httpx.get(access["url"], headers={"Range": "bytes=0-1023"}, timeout=10)
        assert part.status_code == 206 and len(part.content) == 1024  # mobile players seek with Range
        # neighbours see the collective alert but never the media
        assert httpx.get(f"{API}/threats/{threat['id']}/media-items", headers=users["komsu"],
                         timeout=10).status_code == 404
        assert httpx.post(f"{API}/media/{video['id']}/access", headers=users["komsu"],
                          timeout=10).status_code == 404
        assert not list(run.media_dir.glob("m-*.jpg")) and not list(run.media_dir.glob("m-*.mp4"))  # uploaded -> local copy deleted
    finally:
        run.stop()


def test_boar_deterrence_video_and_one_media_set_per_event(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge(150)
    try:
        run.simulate("boar", 26)
        threat = threat_of(run, users["demo"])
        detail = httpx.get(f"{API}/threats/{threat['id']}", headers=users["demo"], timeout=10).json()
        assert detail["deterrenceApplied"] is True
        items = ready(users["demo"], f"threats/{threat['id']}/media-items")
        assert len(items) == 2  # exactly one photo + one clip although the boar was seen ~12 s
        video = next(i for i in items if i["kind"] == "video")
        assert video["durationS"] >= 8.0  # pre-roll + the deterrence period + post-roll
    finally:
        run.stop()


def test_human_media_reaches_only_the_owner(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge(150)
    try:
        run.simulate("human", 24)
        notif = wait_for(lambda: new_notifications(users["demo"], run.started, "human_detected"))[0]
        hid = notif["humanDetectionId"]
        assert hid  # the notification opens the human detail screen
        items = ready(users["demo"], f"human-detections/{hid}/media")
        assert all(i["isSimulated"] for i in items)
        assert new_threats(users["demo"], run.started) == []  # a person is never a threat
        assert httpx.get(f"{API}/human-detections/{hid}/media", headers=users["komsu"], timeout=10).status_code == 404
        assert new_notifications(users["komsu"], run.started) == []
    finally:
        run.stop()


def test_human_and_animal_together_keep_separate_media(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge(150)
    try:
        run.simulate("human_and_boar", 26)
        threat = threat_of(run, users["demo"])
        hid = wait_for(lambda: new_notifications(users["demo"], run.started, "human_detected"))[0]["humanDetectionId"]
        animal = ready(users["demo"], f"threats/{threat['id']}/media-items")
        human = ready(users["demo"], f"human-detections/{hid}/media")
        assert {i["id"] for i in animal}.isdisjoint({i["id"] for i in human})
    finally:
        run.stop()


def test_human_media_not_transferred_without_permission(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path, extra="[human_safety]\nshare_images = false\n")
    run.start_bridge(120)
    try:
        run.simulate("human", 24)
        hid = wait_for(lambda: new_notifications(users["demo"], run.started, "human_detected"))[0]["humanDetectionId"]
        time.sleep(10)  # give the bridge time to (not) upload
        assert media_of(users["demo"], f"human-detections/{hid}/media") == []
        assert list(run.media_dir.glob("m-*.jpg"))  # kept locally until retention, never sent
    finally:
        run.stop()


def test_outage_keeps_media_locally_and_uploads_later(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.simulate("bear", 26)  # no bridge: the network is "down"
    assert len(list(run.media_dir.glob("m-*.mp4"))) == 1 and len(list(run.media_dir.glob("m-*.jpg"))) == 1
    run.start_bridge(150)
    try:
        threat = threat_of(run, users["demo"])
        ready(users["demo"], f"threats/{threat['id']}/media-items")
        assert not list(run.media_dir.glob("m-*.mp4"))
    finally:
        run.stop()


def test_bridge_crash_and_restart_does_not_duplicate_media(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.simulate("bear", 26)
    run.start_bridge(150)
    time.sleep(4)
    assert run.bridge is not None
    run.bridge.kill()  # abrupt, possibly mid-upload
    run.bridge.communicate()
    run.start_bridge(150)
    try:
        threat = threat_of(run, users["demo"])
        items = ready(users["demo"], f"threats/{threat['id']}/media-items")
        assert len(items) == 2
    finally:
        run.stop()


def test_invalid_frames_give_a_threat_without_media(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    run = Run(tmp_path)
    run.start_bridge(120)
    try:
        run.simulate("invalid_frames", 26)
        threat = threat_of(run, users["demo"])
        time.sleep(8)
        assert media_of(users["demo"], f"threats/{threat['id']}/media-items") == []
        assert not list(run.media_dir.glob("m-*"))
    finally:
        run.stop()


def test_live_stream_and_event_video_work_together(tmp_path, users) -> None:  # type: ignore[no-untyped-def]
    import imageio_ffmpeg
    import os
    import shutil

    ffdir = tmp_path / "ffbin"
    ffdir.mkdir()
    shutil.copy(imageio_ffmpeg.get_ffmpeg_exe(), ffdir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
    env = {**os.environ, "PATH": str(ffdir) + os.pathsep + os.environ.get("PATH", "")}
    from .test_backend_e2e import DEVICES

    sim_dir = DEVICES.parent
    python = sim_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin") / "python"
    stream = subprocess.Popen([str(python if python.exists() else sys.executable), "simulator.py", "--device",
                               "SIM-DEMO-1", "stream", "--seconds", "70"], cwd=sim_dir, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run = Run(tmp_path)
    run.start_bridge(150)
    try:
        run.simulate("bear", 26)
        threat = threat_of(run, users["demo"])
        ready(users["demo"], f"threats/{threat['id']}/media-items")
        dev = next(d for d in httpx.get(f"{API}/devices", headers=users["demo"], timeout=10).json()
                   if d["serialNumber"] == "SIM-DEMO-1")
        cam = httpx.get(f"{API}/apiaries/{dev['apiaryId']}/cameras", headers=users["demo"], timeout=10).json()[0]
        session = httpx.post(f"{API}/cameras/{cam['id']}/stream-session", headers=users["demo"], timeout=10).json()
        playlist = wait_for(lambda: (lambda r: r if r.status_code == 200 and "#EXTM3U" in r.text else None)(
            httpx.get(session["playbackUrl"], timeout=10)), timeout=30)
        assert playlist.status_code == 200  # the live HLS path is untouched by event media
    finally:
        run.stop()
        stream.terminate()
        stream.wait(20)


def test_root_cwd_constant() -> None:
    assert (ROOT / "bridge_main.py").is_file()
