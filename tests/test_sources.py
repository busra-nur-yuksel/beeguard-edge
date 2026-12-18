"""Frame sources: mock, video file, image folder, Picamera2 (fake library)."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import numpy as np
import pytest

from vision.camera import (
    CameraError,
    ImageFolderSource,
    MockFrameSource,
    Picamera2Source,
    VideoFileSource,
)

cv2 = pytest.importorskip("cv2")


def write_video(path: Path, frames: int = 5, size: tuple[int, int] = (64, 48)) -> Path:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10.0, size)
    assert writer.isOpened()
    for i in range(frames):
        writer.write(np.full((size[1], size[0], 3), i * 40, np.uint8))
    writer.release()
    return path


def write_images(directory: Path, n: int = 3) -> None:
    # imencode + tofile: cv2.imwrite fails on non-ASCII Windows paths
    for i in range(n):
        ok, buf = cv2.imencode(".png", np.full((40, 50, 3), i * 50, np.uint8))
        assert ok
        buf.tofile(str(directory / f"img{i}.png"))


def test_read_image_handles_non_ascii_paths(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from vision.camera import read_image

    folder = tmp_path / "BÜŞRA_görüntü"
    folder.mkdir()
    write_images(folder, 1)
    image = read_image(folder / "img0.png")
    assert image is not None and image.shape == (40, 50, 3)
    assert read_image(folder / "missing.png") is None


def test_mock_source_with_image_factory(clock) -> None:  # type: ignore[no-untyped-def]
    src = MockFrameSource(image_factory=lambda i: np.zeros((4, 4, 3), np.uint8), clock=clock)
    src.open()
    frame = src.read()
    assert frame.frame_id == 1 and frame.data.shape == (4, 4, 3)
    assert frame.captured_at == clock.now and frame.wall_time > 0 and frame.source == "mock"


def test_video_source_reads_bgr_frames_and_loops(tmp_path, clock) -> None:  # type: ignore[no-untyped-def]
    src = VideoFileSource(write_video(tmp_path / "v.avi"), loop=True, realtime=False, clock=clock)
    src.open()
    frames = [src.read() for _ in range(7)]  # 5 frames + 2 after looping
    src.close()
    assert [f.frame_id for f in frames] == list(range(1, 8))
    assert frames[0].data.shape == (48, 64, 3) and frames[0].data.dtype == np.uint8
    assert frames[0].source == "video:v.avi"


def test_video_source_end_without_loop(tmp_path) -> None:  # type: ignore[no-untyped-def]
    src = VideoFileSource(write_video(tmp_path / "v.avi", frames=2), loop=False, realtime=False)
    src.open()
    src.read()
    src.read()
    with pytest.raises(CameraError, match="end of video"):
        src.read()


def test_video_source_missing_file(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(CameraError, match="not found"):
        VideoFileSource(tmp_path / "nope.mp4").open()
    with pytest.raises(CameraError, match="not open"):
        VideoFileSource(tmp_path / "nope.mp4").read()


def test_image_folder_source(tmp_path) -> None:  # type: ignore[no-untyped-def]
    write_images(tmp_path)
    (tmp_path / "notes.txt").write_text("ignored")
    src = ImageFolderSource(tmp_path, loop=False)
    src.open()
    assert [p.name for p in src.files] == ["img0.png", "img1.png", "img2.png"]
    frames = [src.read() for _ in range(3)]
    assert frames[1].data[0, 0, 0] == 50 and frames[2].source == "image:img2.png"
    with pytest.raises(CameraError, match="end of image folder"):
        src.read()


def test_image_folder_errors(tmp_path) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(CameraError, match="not found"):
        ImageFolderSource(tmp_path / "missing").open()
    with pytest.raises(CameraError, match="no images"):
        ImageFolderSource(tmp_path).open()
    (tmp_path / "broken.jpg").write_bytes(b"not a jpeg")
    src = ImageFolderSource(tmp_path)
    src.open()
    with pytest.raises(CameraError, match="cannot decode"):
        src.read()


# ---- Picamera2 (fake library: the real one only exists on the Pi) ----------------------


class FakePicamera2:
    instances: list[FakePicamera2] = []

    def __init__(self, index: int) -> None:
        self.index = index
        self.config_args: dict = {}
        self.started = self.closed = False
        self.timeout_next = False
        FakePicamera2.instances.append(self)

    def create_video_configuration(self, **kwargs):  # type: ignore[no-untyped-def]
        self.config_args = kwargs
        return kwargs

    def configure(self, config) -> None:  # type: ignore[no-untyped-def]
        self.configured = config

    def start(self) -> None:
        self.started = True

    def capture_array(self, name: str, wait=None):  # type: ignore[no-untyped-def]
        assert wait is False  # must not block without a timeout
        return ("job", name)

    def wait(self, job, timeout=None):  # type: ignore[no-untyped-def]
        assert timeout is not None
        if self.timeout_next:
            raise TimeoutError("frame start timeout")
        return np.zeros((616, 820, 3), np.uint8)

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_picamera2(monkeypatch):  # type: ignore[no-untyped-def]
    FakePicamera2.instances.clear()
    monkeypatch.setitem(sys.modules, "picamera2", types.SimpleNamespace(Picamera2=FakePicamera2))
    return FakePicamera2


def make_camera(clock=None) -> Picamera2Source:  # type: ignore[no-untyped-def]
    kwargs = {"clock": clock} if clock else {}
    return Picamera2Source(width=820, height=616, fps=10.0, sensor_size=(1640, 1232),
                           capture_timeout_s=2.0, **kwargs)


def test_picamera2_configuration(fake_picamera2) -> None:  # type: ignore[no-untyped-def]
    cam = make_camera()
    cam.open()
    fake = fake_picamera2.instances[0]
    args = fake.config_args
    assert args["main"] == {"size": (820, 616), "format": "RGB888"}
    assert args["raw"] == {"size": (1640, 1232)}  # full field of view sensor mode
    assert args["controls"]["FrameDurationLimits"] == (100_000, 100_000)
    assert fake.started
    frame = cam.read()
    assert frame.data.shape == (616, 820, 3) and frame.source == "picamera2"
    cam.close()
    assert fake.closed


def test_picamera2_timeout_becomes_camera_error(fake_picamera2) -> None:  # type: ignore[no-untyped-def]
    cam = make_camera()
    cam.open()
    fake_picamera2.instances[0].timeout_next = True
    with pytest.raises(CameraError, match="timeout"):
        cam.read()


def test_picamera2_missing_library(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setitem(sys.modules, "picamera2", None)
    with pytest.raises(CameraError, match="picamera2 not available"):
        make_camera().open()
