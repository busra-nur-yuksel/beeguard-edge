"""Media cost measurement (Stage 5E; run again on the Raspberry Pi in Stage 6).

    python tools/media_benchmark.py [--config configs/sim_bridge.toml] [--seconds 10]

Measures with synthetic frames (no camera): JPEG compression per frame for the
ring buffer, the buffer's real memory for ``pre_s``, the photo size, and the
ffmpeg encode speed (real-time factor) and CPU time of the child process for a
clip of ``seconds`` at ``video_fps``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import load_config  # noqa: E402
from media.encoder import FfmpegClipWriter, find_ffmpeg  # noqa: E402
from media.mp4 import valid_mp4  # noqa: E402
from media.synthetic import scene  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config", action="append", default=[])
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--source-width", type=int, default=1280)
    p.add_argument("--source-height", type=int, default=960)
    args = p.parse_args(argv)
    import cv2

    m = load_config(*args.config).media
    n = int(args.seconds * m.video_fps)
    frames = [scene(i / m.video_fps, width=args.source_width, height=args.source_height) for i in range(n)]
    enc_ms, jpegs = [], []
    for img in frames:
        t0 = time.perf_counter()
        small = cv2.resize(img, (m.video_width, m.video_height), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, m.buffer_jpeg_quality])
        enc_ms.append((time.perf_counter() - t0) * 1000)
        jpegs.append(buf.tobytes())
    pre_frames = int(m.pre_s * m.video_fps)
    ring_bytes = sum(len(j) for j in jpegs[:pre_frames])
    raw_bytes = pre_frames * m.video_width * m.video_height * 3
    t0 = time.perf_counter()
    ok, photo = cv2.imencode(".jpg", frames[0], [cv2.IMWRITE_JPEG_QUALITY, m.photo_jpeg_quality])
    photo_ms = (time.perf_counter() - t0) * 1000
    result = {
        "frames": n, "source": f"{args.source_width}x{args.source_height}",
        "video": f"{m.video_width}x{m.video_height}@{m.video_fps}", "codec": m.video_codec,
        "buffer_jpeg_ms_mean": round(statistics.mean(enc_ms), 2),
        "buffer_jpeg_ms_p95": round(sorted(enc_ms)[int(len(enc_ms) * 0.95)], 2),
        "buffer_jpeg_kb_mean": round(statistics.mean(len(j) for j in jpegs) / 1024, 1),
        "ring_pre_s_mb": round(ring_bytes / 2**20, 2), "ring_raw_equivalent_mb": round(raw_bytes / 2**20, 1),
        "photo_kb": round(len(photo) / 1024, 1), "photo_ms": round(photo_ms, 1),
    }
    ffmpeg = find_ffmpeg(m)
    if ffmpeg:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "clip.mp4"
            writer = FfmpegClipWriter(ffmpeg, m, out)
            t0 = time.perf_counter()
            for j in jpegs:
                writer.write(j)
            ok_close, err = writer.close()
            wall = time.perf_counter() - t0
            cpu = None
            try:
                import psutil  # child CPU of this process (ffmpeg has exited)

                c = psutil.Process().cpu_times()
                cpu = round(c.children_user + c.children_system, 2)
            except Exception:
                pass
            result.update({
                "ffmpeg_ok": ok_close, "ffmpeg_error": err or None, "clip_s": round(n / m.video_fps, 1),
                "encode_wall_s": round(wall, 2), "realtime_factor": round((n / m.video_fps) / wall, 1),
                "ffmpeg_cpu_s": cpu, "clip_kb": round(out.stat().st_size / 1024, 1) if out.exists() else None,
                "clip_duration_s": valid_mp4(out) if out.exists() else None,
            })
    else:
        result["ffmpeg"] = "not found"
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
