"""Frame sources sharing one contract (:class:`FrameSource`).

* :class:`MockFrameSource` - empty or synthetic frames, failures injectable.
* :class:`VideoFileSource` - recorded video via OpenCV.
* :class:`ImageFolderSource` - still images via OpenCV.
* :class:`Picamera2Source` - IMX219 NoIR on the Raspberry Pi via Picamera2.

All sources return BGR uint8 frames (what OpenCV and Ultralytics expect;
Picamera2's "RGB888" format is BGR-ordered in memory). Libraries are
imported lazily in ``open()``, so importing this module never touches the
camera. ``read()`` runs inside the vision worker thread; it may block, but
never longer than its timeout.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from hardware.interfaces import DEFAULT_CLOCK, Clock
from vision.types import Frame

log = logging.getLogger(__name__)

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".bmp")


class CameraError(RuntimeError):
    """Frame could not be captured (timeout, disconnected sensor, end of file, ...)."""


def read_image(path: str | Path) -> Any:
    """Decode an image file to BGR uint8; None if unreadable.

    Uses ``imdecode`` on the raw bytes because ``cv2.imread`` fails on
    non-ASCII paths on Windows (e.g. a user folder with Turkish letters).
    """
    import cv2
    import numpy as np

    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


class FrameSource(Protocol):
    def open(self) -> None: ...

    def read(self) -> Frame:
        """Return the next frame (may block up to the source's timeout). Raises CameraError."""
        ...

    def close(self) -> None: ...


class MockFrameSource:
    """Produces frames without hardware; failures and delays can be injected.

    ``image_factory(frame_id)`` may return a numpy image; by default frames
    carry no image (``data=None``), which is enough for logic tests.
    """

    def __init__(
        self,
        *,
        frame_interval_s: float = 0.0,
        image_factory: Callable[[int], Any] | None = None,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._interval = frame_interval_s
        self._factory = image_factory
        self._clock = clock
        self._next_id = 0
        self._opened = False
        self._stop = threading.Event()
        self.fail_reads = False
        self.read_count = 0

    def open(self) -> None:
        self._opened = True
        self._stop.clear()

    def read(self) -> Frame:
        if not self._opened:
            raise CameraError("mock camera not open")
        if self._interval > 0:
            self._stop.wait(self._interval)
        if self.fail_reads:
            raise CameraError("simulated frame start timeout")
        self._next_id += 1
        self.read_count += 1
        data = self._factory(self._next_id) if self._factory else None
        return Frame(self._next_id, self._clock(), data, time.time(), "mock")

    def close(self) -> None:
        self._opened = False
        self._stop.set()


class VideoFileSource:
    def __init__(
        self,
        path: str | Path,
        *,
        loop: bool = True,
        realtime: bool = True,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._path = Path(path)
        self._loop = loop
        self._realtime = realtime
        self._clock = clock
        self._cap: Any = None
        self._frame_period = 0.0
        self._next_due = 0.0
        self._next_id = 0
        self._stop = threading.Event()

    def open(self) -> None:
        if not self._path.is_file():
            raise CameraError(f"video file not found: {self._path}")
        try:
            import cv2
        except ImportError as exc:
            raise CameraError("OpenCV (cv2) is required for video sources") from exc
        cap = cv2.VideoCapture(str(self._path))
        if not cap.isOpened():
            raise CameraError(f"cannot open video: {self._path}")
        fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        self._frame_period = 1.0 / fps if self._realtime and fps > 0 else 0.0
        self._cap = cap
        self._stop.clear()
        self._next_due = self._clock()
        log.info("video source %s opened (%.1f fps)", self._path.name, fps)

    def read(self) -> Frame:
        if self._cap is None:
            raise CameraError("video source not open")
        if self._frame_period:
            wait = self._next_due - self._clock()
            if wait > 0:
                self._stop.wait(wait)
            self._next_due = max(self._next_due + self._frame_period, self._clock())
        ok, image = self._cap.read()
        if not ok and self._loop:
            import cv2

            self._cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, image = self._cap.read()
        if not ok or image is None:
            raise CameraError("end of video")
        self._next_id += 1
        return Frame(self._next_id, self._clock(), image, time.time(), f"video:{self._path.name}")

    def close(self) -> None:
        self._stop.set()
        if self._cap is not None:
            self._cap.release()
            self._cap = None


class ImageFolderSource:
    def __init__(
        self,
        directory: str | Path,
        *,
        loop: bool = True,
        interval_s: float = 0.0,
        clock: Clock = DEFAULT_CLOCK,
    ) -> None:
        self._dir = Path(directory)
        self._loop = loop
        self._interval = interval_s
        self._clock = clock
        self._files: list[Path] = []
        self._index = 0
        self._next_id = 0
        self._stop = threading.Event()
        self._cv2: Any = None

    @property
    def files(self) -> list[Path]:
        return list(self._files)

    def open(self) -> None:
        if not self._dir.is_dir():
            raise CameraError(f"image directory not found: {self._dir}")
        try:
            import cv2
        except ImportError as exc:
            raise CameraError("OpenCV (cv2) is required for image sources") from exc
        self._cv2 = cv2
        self._files = sorted(p for p in self._dir.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)
        if not self._files:
            raise CameraError(f"no images in {self._dir}")
        self._index = 0
        self._stop.clear()

    def read(self) -> Frame:
        if self._cv2 is None:
            raise CameraError("image source not open")
        if self._index >= len(self._files):
            if not self._loop:
                raise CameraError("end of image folder")
            self._index = 0
        if self._interval > 0:
            self._stop.wait(self._interval)
        path = self._files[self._index]
        self._index += 1
        image = read_image(path)
        if image is None:
            raise CameraError(f"cannot decode image: {path.name}")
        self._next_id += 1
        return Frame(self._next_id, self._clock(), image, time.time(), f"image:{path.name}")

    def close(self) -> None:
        self._stop.set()
        self._cv2 = None


class Picamera2Source:
    """IMX219 NoIR via Picamera2 (Raspberry Pi only; not testable on Windows).

    * A full-FOV sensor mode is requested explicitly; the ISP scales it.
    * The NoIR tuning file is loaded (``tuning_file``), so AWB/colour match
      the IR-cut-less module.
    * ``captured_at`` comes from the sensor timestamp (``SensorTimestamp``,
      start of exposure, nanoseconds on the kernel monotonic clock), NOT
      from the moment the frame was read. A frame that waited in a buffer is
      therefore seen as old. Missing or implausible timestamps reject the
      frame (freshness cannot be proven).
    * Every capture has a timeout. After a timeout the camera is restarted
      on the next read, so an abandoned request cannot block later captures.

    ASSUMPTION (verify on the Pi, Stage 5): SensorTimestamp uses the same
    clock as ``time.monotonic()`` (CLOCK_MONOTONIC / BOOTTIME without suspend).
    """

    def __init__(
        self,
        *,
        width: int,
        height: int,
        fps: float,
        sensor_size: tuple[int, int],
        capture_timeout_s: float,
        camera_index: int = 0,
        tuning_file: str = "",
        max_timestamp_age_s: float = 5.0,
        clock: Clock = DEFAULT_CLOCK,
        mono_clock: Clock = time.monotonic,
    ) -> None:
        self._size = (width, height)
        self._fps = fps
        self._sensor_size = sensor_size
        self._timeout = capture_timeout_s
        self._index = camera_index
        self._tuning_file = tuning_file
        self._max_ts_age = max_timestamp_age_s
        self._clock = clock
        self._mono = mono_clock
        self._cam: Any = None
        self._needs_restart = False
        self._next_id = 0
        self.restarts = 0

    def open(self) -> None:
        try:
            from picamera2 import Picamera2
        except ImportError as exc:
            raise CameraError("picamera2 not available (Raspberry Pi OS: apt install python3-picamera2)") from exc
        try:
            if self._tuning_file:
                tuning = Picamera2.load_tuning_file(self._tuning_file)
                cam = Picamera2(self._index, tuning=tuning)
            else:
                cam = Picamera2(self._index)
            frame_us = int(1_000_000 / self._fps)
            config = cam.create_video_configuration(
                main={"size": self._size, "format": "RGB888"},
                raw={"size": self._sensor_size},
                controls={"FrameDurationLimits": (frame_us, frame_us)},
                buffer_count=2,  # few buffers: keep frames fresh
            )
            cam.configure(config)
            cam.start()
        except Exception as exc:  # libcamera raises various error types
            raise CameraError(f"camera start failed: {exc}") from exc
        self._cam = cam
        self._needs_restart = False
        log.info("Picamera2 started: %s from sensor mode %s @ %.1f fps (tuning %s)",
                 self._size, self._sensor_size, self._fps, self._tuning_file or "default")

    def _restart(self) -> None:
        log.warning("restarting camera after a capture failure")
        self.close()
        self.restarts += 1
        self.open()

    def read(self) -> Frame:
        if self._cam is None:
            raise CameraError("camera not open")
        if self._needs_restart:
            self._restart()
        try:
            job = self._cam.capture_request(wait=False)
            request = self._cam.wait(job, timeout=self._timeout)
        except TimeoutError as exc:
            self._needs_restart = True
            raise CameraError(f"capture timeout after {self._timeout}s") from exc
        except Exception as exc:
            self._needs_restart = True
            raise CameraError(f"capture failed: {exc}") from exc
        try:
            image = request.make_array("main")
            metadata = request.get_metadata()
        finally:
            request.release()
        if image is None:
            raise CameraError("capture returned no image")
        captured_at = self._captured_at(metadata)
        self._next_id += 1
        return Frame(self._next_id, captured_at, image, time.time(), "picamera2")

    def _captured_at(self, metadata: dict[str, Any]) -> float:
        ts_ns = metadata.get("SensorTimestamp") if isinstance(metadata, dict) else None
        if not isinstance(ts_ns, (int, float)) or ts_ns <= 0:
            raise CameraError("frame has no SensorTimestamp: freshness cannot be verified")
        age = self._mono() - ts_ns / 1e9
        if age < -0.05 or age > self._max_ts_age:
            raise CameraError(f"implausible sensor timestamp (age {age:.3f}s)")
        return self._clock() - max(0.0, age)

    def close(self) -> None:
        if self._cam is not None:
            try:
                self._cam.stop()
                self._cam.close()
            except Exception:
                log.exception("camera close failed")
            self._cam = None
