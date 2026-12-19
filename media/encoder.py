"""H.264/MP4 encoding in an ffmpeg CHILD PROCESS (Stage 5E).

Strategy (see docs/integration/media.md):

* The media thread pipes JPEG frames (already compressed for the ring buffer) to
  ffmpeg as an MJPEG stream (``-f image2pipe -c:v mjpeg``): no decoding in Python.
* ffmpeg encodes with ``media.video_codec``: ``libx264`` (software; Windows
  simulation) or ``h264_v4l2m2m`` (Raspberry Pi 4 hardware encoder; NOT verified,
  Stage 6). ``+faststart`` puts the index first so phones can start playback early.
* The child runs with lowered priority and ``video_threads`` threads so the
  control loop and YOLO keep their CPU. It never touches the camera.

Alternative for Stage 6 (not implemented, needs the real camera): Picamera2's
H264Encoder with a CircularOutput on a second (lores) stream records full-rate
video with a hardware pre-buffer, independent of the inference rate.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from config import MediaConfig


def find_ffmpeg(cfg: MediaConfig) -> str | None:
    if cfg.ffmpeg_path:
        return cfg.ffmpeg_path if Path(cfg.ffmpeg_path).exists() or shutil.which(cfg.ffmpeg_path) else None
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:  # Windows simulation: pip install imageio-ffmpeg
        import imageio_ffmpeg

        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        return None


def ffmpeg_command(ffmpeg: str, cfg: MediaConfig, output: Path) -> list[str]:
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "image2pipe", "-c:v", "mjpeg", "-framerate", str(cfg.video_fps), "-i", "-",
           "-an", "-c:v", cfg.video_codec]
    if cfg.video_codec == "libx264":
        cmd += ["-preset", cfg.video_preset, "-crf", str(cfg.video_crf)]
    else:  # hardware encoders take a bitrate instead of a CRF
        cmd += ["-b:v", "1M"]
    cmd += ["-threads", str(cfg.video_threads), "-pix_fmt", "yuv420p",
            "-vf", f"scale={cfg.video_width}:{cfg.video_height}",
            "-movflags", "+faststart", "-f", "mp4", str(output)]
    return cmd


class FfmpegClipWriter:
    def __init__(self, ffmpeg: str, cfg: MediaConfig, output: Path) -> None:
        self.output = output
        self.frames = 0
        self.bytes_in = 0
        kwargs: dict = {"stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        else:
            kwargs["preexec_fn"] = lambda: os.nice(10)  # noqa: PLW1509 - lower than the controller
        self._proc = subprocess.Popen(ffmpeg_command(ffmpeg, cfg, output), **kwargs)

    def write(self, jpeg: bytes) -> bool:
        if self._proc.stdin is None or self._proc.poll() is not None:
            return False
        try:
            self._proc.stdin.write(jpeg)
        except (BrokenPipeError, OSError, ValueError):
            return False
        self.frames += 1
        self.bytes_in += len(jpeg)
        return True

    def close(self, timeout_s: float = 60.0) -> tuple[bool, str]:
        """Finish the file. Returns (ok, error text without paths or secrets)."""
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            _, err = self._proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.communicate()
            return False, "encoder timeout"
        if self._proc.returncode != 0:
            text = (err or b"").decode("utf-8", "replace").strip().splitlines()
            return False, f"encoder exit {self._proc.returncode}: {text[-1][:160] if text else ''}"
        return True, ""

    def kill(self) -> None:
        if self._proc.poll() is None:
            self._proc.kill()
            try:
                self._proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
