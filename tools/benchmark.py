"""Vision performance benchmark (intended for the Raspberry Pi 4; runs anywhere).

Measures per-frame latency of frame decoding, the quality gate, the wildlife
model, the human safety model and both together, plus FPS, CPU, RAM, SoC
temperature and throttling flags. No GPIO, relay or servo is touched.

    python -m tools.benchmark --config configs/wildlife.toml --images DIR
    python -m tools.benchmark --config configs/wildlife.toml --video clip.mp4 --frames 100
    python -m tools.benchmark --config configs/wildlife.toml --synthetic --imgsz 320

The JSON report is written to logs/benchmarks/ (not committed).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import BeeGuardConfig, load_config, resolve_path  # noqa: E402
from tools.sysmon import SystemSampler, platform_info, throttled_flags  # noqa: E402
from vision.camera import FrameSource, ImageFolderSource, MockFrameSource, VideoFileSource  # noqa: E402
from vision.detector import YoloHumanDetector, YoloWildlifeDetector, set_inference_threads  # noqa: E402
from vision.quality import FrameQualityChecker  # noqa: E402

MODES = ("wildlife", "human", "both")


def latency_stats(values_s: list[float]) -> dict[str, float]:
    ms = sorted(v * 1000.0 for v in values_s)
    if not ms:
        return {}
    p95 = ms[min(len(ms) - 1, max(0, round(0.95 * (len(ms) - 1))))]
    return {
        "n": len(ms),
        "mean_ms": round(statistics.fmean(ms), 2),
        "p50_ms": round(statistics.median(ms), 2),
        "p95_ms": round(p95, 2),
        "max_ms": round(ms[-1], 2),
        "fps": round(1000.0 / statistics.fmean(ms), 2),
    }


def synthetic_image(frame_id: int, width: int = 820, height: int = 616) -> Any:
    import numpy as np

    rng = np.random.default_rng(frame_id)
    return rng.integers(0, 255, (height, width, 3), dtype=np.uint8)


def make_source(args: argparse.Namespace) -> FrameSource:
    if args.images:
        return ImageFolderSource(args.images, loop=True)
    if args.video:
        return VideoFileSource(args.video, loop=True, realtime=False)
    return MockFrameSource(image_factory=synthetic_image)


def load_frames(source: FrameSource, count: int) -> tuple[list[Any], list[float]]:
    frames, read_times = [], []
    source.open()
    try:
        for _ in range(count):
            t0 = time.perf_counter()
            frame = source.read()
            read_times.append(time.perf_counter() - t0)
            frames.append(frame)
    finally:
        source.close()
    return frames, read_times


def time_calls(fn: Callable[[Any], Any], images: list[Any], warmup: int) -> list[float]:
    for image in images[:warmup]:
        fn(image)
    out = []
    for image in images:
        t0 = time.perf_counter()
        fn(image)
        out.append(time.perf_counter() - t0)
    return out


def run(cfg: BeeGuardConfig, args: argparse.Namespace) -> dict[str, Any]:
    v = cfg.vision
    wildlife_cfg = replace(v.wildlife_model, imgsz=args.imgsz or v.wildlife_model.imgsz)
    human_cfg = replace(v.human_model, imgsz=args.human_imgsz or args.imgsz or v.human_model.imgsz)

    frames, read_times = load_frames(make_source(args), args.frames)
    images = [f.data for f in frames]
    report: dict[str, Any] = {
        "created": datetime.now().isoformat(timespec="seconds"),
        "platform": platform_info(),
        "throttled_before": throttled_flags(),
        "input": {
            "kind": "images" if args.images else "video" if args.video else "synthetic",
            "path": args.images or args.video,
            "frames": len(images),
            "resolution": list(images[0].shape[1::-1]) if images else None,
        },
        "settings": {
            "wildlife_imgsz": wildlife_cfg.imgsz,
            "human_imgsz": human_cfg.imgsz,
            "device": wildlife_cfg.device,
            "warmup": args.warmup,
        },
        "decode": latency_stats(read_times),
        "results": {},
    }
    try:
        import torch

        report["settings"]["torch_threads"] = torch.get_num_threads()
        report["settings"]["torch"] = torch.__version__
    except ImportError:
        pass

    checker = FrameQualityChecker(v.quality)
    report["quality_gate"] = latency_stats(time_calls(lambda im: checker.check(im, 0.0), images, 2))

    wildlife = YoloWildlifeDetector(wildlife_cfg, resolve_path(wildlife_cfg.path))
    human = YoloHumanDetector(human_cfg, resolve_path(human_cfg.path)) if v.human_model.path else None
    runners: dict[str, Callable[[Any], Any]] = {"wildlife": wildlife.infer}
    if human is not None:
        runners["human"] = human.infer

        def both(image: Any) -> None:
            wildlife.infer(image)
            human.infer(image)

        runners["both"] = both

    for mode in args.modes:
        if mode not in runners:
            report["results"][mode] = {"skipped": "model not configured"}
            continue
        with SystemSampler(interval_s=0.5) as sampler:
            t0 = time.perf_counter()
            times = time_calls(runners[mode], images, args.warmup)
            wall = time.perf_counter() - t0
        stats = latency_stats(times)
        stats["wall_s"] = round(wall, 2)
        report["results"][mode] = {"latency": stats, "system": sampler.summary()}
        print(f"{mode:9s} p50 {stats['p50_ms']:8.1f} ms  p95 {stats['p95_ms']:8.1f} ms  "
              f"fps {stats['fps']:6.2f}")
    report["throttled_after"] = throttled_flags()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BeeGuard vision benchmark")
    parser.add_argument("--config", action="append", default=[], help="config overlay(s)")
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--images", help="folder of images")
    src.add_argument("--video", help="video file")
    src.add_argument("--synthetic", action="store_true", help="random-noise frames (default)")
    parser.add_argument("--frames", type=int, default=50)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--imgsz", type=int, help="override inference size for both models")
    parser.add_argument("--human-imgsz", type=int, help="override human model inference size")
    parser.add_argument("--modes", default="wildlife,human,both")
    parser.add_argument("--threads", type=int, default=0, help="torch CPU threads (0 = config)")
    parser.add_argument("--out", default=str(ROOT / "logs" / "benchmarks"))
    args = parser.parse_args(argv)
    args.modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    bad = [m for m in args.modes if m not in MODES]
    if bad:
        parser.error(f"unknown modes {bad}; choose from {MODES}")

    cfg = load_config(*args.config)
    if cfg.vision.detector != "yolo":
        parser.error("config has no YOLO detector; add --config configs/wildlife.toml")
    set_inference_threads(args.threads or cfg.vision.inference_threads)
    report = run(cfg, args)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"benchmark-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"report: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
