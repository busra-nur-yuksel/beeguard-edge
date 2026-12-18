"""Offline detection check on a YOLO-format folder (images/ + labels/).

Runs the configured wildlife and human models on every image and compares
them with the ground-truth boxes (IoU >= 0.5, same BeeGuard label), applying
the *policy* thresholds (species ``min_confidence``, ``human_min_confidence``).

    python -m tools.evaluate --config configs/wildlife.toml \
        --dataset E:/bear_project1/Badger-1/test --class-map 0=badger

IMPORTANT: this is not a validation of field performance. It only says how
the models behave on these particular images, which may even have been part
of the training data. Field validation needs footage from the real site and
camera (Stage 5).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import BeeGuardConfig, load_config, resolve_path  # noqa: E402
from vision.camera import IMAGE_SUFFIXES, read_image  # noqa: E402
from vision.detector import YoloHumanDetector, YoloWildlifeDetector, set_inference_threads  # noqa: E402
from vision.types import Detection  # noqa: E402


def iou(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def read_labels(path: Path, class_map: dict[int, str]) -> list[tuple[str, tuple[float, ...]]]:
    """YOLO txt (class cx cy w h, normalized) -> [(label, xyxy)]; unmapped classes skipped."""
    out = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        cid = int(float(parts[0]))
        if cid not in class_map:
            continue
        values = list(map(float, parts[1:]))
        if len(values) == 4:  # box: cx cy w h
            cx, cy, w, h = values
            box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
        elif len(values) % 2 == 0:  # polygon: x1 y1 x2 y2 ... -> bounding box
            xs, ys = values[0::2], values[1::2]
            box = (min(xs), min(ys), max(xs), max(ys))
        else:
            continue
        out.append((class_map[cid], box))
    return out


def policy_threshold(cfg: BeeGuardConfig, label: str) -> float:
    if label in cfg.vision.human_labels:
        return cfg.vision.human_min_confidence
    policy = cfg.deterrence.species.get(label)
    return policy.min_confidence if policy else cfg.vision.unknown_block_confidence


def evaluate(cfg: BeeGuardConfig, dataset: Path, class_map: dict[int, str], limit: int | None) -> dict[str, Any]:
    v = cfg.vision
    wildlife = YoloWildlifeDetector(v.wildlife_model, resolve_path(v.wildlife_model.path))
    human = YoloHumanDetector(v.human_model, resolve_path(v.human_model.path)) if v.human_model.enabled else None

    images_dir = dataset / "images"
    labels_dir = dataset / "labels"
    files = sorted(p for p in images_dir.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES)[:limit]
    gt_count: dict[str, int] = defaultdict(int)
    matched: dict[str, int] = defaultdict(int)
    pred_count: dict[str, int] = defaultdict(int)
    pred_matched: dict[str, int] = defaultdict(int)
    images_with_human_gt = images_human_found = 0
    for img_path in files:
        image = read_image(img_path)
        if image is None:
            continue
        gts = read_labels(labels_dir / f"{img_path.stem}.txt", class_map)
        preds: list[Detection] = wildlife.infer(image) + (human.infer(image) if human else [])
        preds = [p for p in preds if p.confidence >= policy_threshold(cfg, p.label)]
        used: set[int] = set()
        for label, box in gts:
            gt_count[label] += 1
            for i, p in enumerate(preds):
                if i not in used and p.label == label and iou(box, p.bbox) >= 0.5:
                    used.add(i)
                    matched[label] += 1
                    break
        for i, p in enumerate(preds):
            pred_count[p.label] += 1
            if i in used:
                pred_matched[p.label] += 1
        if any(label in v.human_labels for label, _ in gts):
            images_with_human_gt += 1
            if any(p.label in v.human_labels for p in preds):
                images_human_found += 1

    labels = sorted(set(gt_count) | set(pred_count))
    per_label = {
        label: {
            "gt_boxes": gt_count[label],
            "recall": round(matched[label] / gt_count[label], 3) if gt_count[label] else None,
            "predictions": pred_count[label],
            "precision": round(pred_matched[label] / pred_count[label], 3) if pred_count[label] else None,
        }
        for label in labels
    }
    return {
        "dataset": str(dataset),
        "images": len(files),
        "class_map": class_map,
        "iou": 0.5,
        "per_label": per_label,
        "images_with_human_gt": images_with_human_gt,
        "images_human_detected": images_human_found,
        "caveat": "not a field validation; images may overlap with training data",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline detection check (YOLO-format folder)")
    parser.add_argument("--config", action="append", default=[])
    parser.add_argument("--dataset", required=True, help="folder with images/ and labels/")
    parser.add_argument("--class-map", required=True,
                        help="dataset class id -> BeeGuard label, e.g. 0=bear,1=person")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--threads", type=int, default=0, help="torch CPU threads (0 = config)")
    args = parser.parse_args(argv)
    class_map = {int(k): v for k, v in (item.split("=") for item in args.class_map.split(","))}
    cfg = load_config(*args.config)
    set_inference_threads(args.threads or cfg.vision.inference_threads)
    result = evaluate(cfg, Path(args.dataset), class_map, args.limit)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
