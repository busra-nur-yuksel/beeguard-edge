"""Benchmark / evaluation helpers (no models needed)."""

from __future__ import annotations

import pytest

from tools import sysmon
from tools.benchmark import latency_stats, synthetic_image
from tools.evaluate import iou, policy_threshold, read_labels

from .helpers import sim_cfg


def test_latency_stats() -> None:
    s = latency_stats([0.1, 0.2, 0.3, 0.4])
    assert s["n"] == 4 and s["mean_ms"] == pytest.approx(250.0)
    assert s["p50_ms"] == pytest.approx(250.0) and s["max_ms"] == pytest.approx(400.0)
    assert s["fps"] == pytest.approx(4.0)
    assert latency_stats([]) == {}


def test_synthetic_image_is_deterministic() -> None:
    a, b = synthetic_image(3), synthetic_image(3)
    assert a.shape == (616, 820, 3) and (a == b).all()


def test_iou() -> None:
    assert iou((0, 0, 1, 1), (0, 0, 1, 1)) == pytest.approx(1.0)
    assert iou((0, 0, 0.5, 1), (0.5, 0, 1, 1)) == 0.0
    assert iou((0, 0, 1, 1), (0, 0, 0.5, 1)) == pytest.approx(0.5)


def test_read_labels_boxes_and_polygons(tmp_path) -> None:  # type: ignore[no-untyped-def]
    f = tmp_path / "a.txt"
    f.write_text(
        "0 0.5 0.5 0.2 0.4\n"  # box
        "1 0.1 0.1 0.3 0.1 0.3 0.4 0.1 0.4\n"  # polygon
        "7 0.5 0.5 0.1 0.1\n"  # unmapped class
        "0 0.5\n",  # junk
        encoding="utf-8",
    )
    labels = read_labels(f, {0: "bear", 1: "person"})
    assert labels[0][0] == "bear" and labels[0][1] == pytest.approx((0.4, 0.3, 0.6, 0.7))
    assert labels[1] == ("person", pytest.approx((0.1, 0.1, 0.3, 0.4)))
    assert len(labels) == 2
    assert read_labels(tmp_path / "missing.txt", {0: "bear"}) == []


def test_policy_threshold() -> None:
    cfg = sim_cfg()
    assert policy_threshold(cfg, "person") == cfg.vision.human_min_confidence
    assert policy_threshold(cfg, "wild_boar") == 0.6
    assert policy_threshold(cfg, "unknown") == cfg.vision.unknown_block_confidence


def test_system_sampler_collects_samples() -> None:
    with sysmon.SystemSampler(interval_s=0.05) as s:
        sum(range(200_000))
    summary = s.summary()
    assert summary["samples"] >= 1
    info = sysmon.platform_info()
    assert info["python"] and info["cpu_count"]


def test_pi_only_metrics_are_none_elsewhere(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(sysmon, "THERMAL_ZONE", tmp_path / "missing")
    monkeypatch.setattr(sysmon.shutil, "which", lambda name: None)
    assert sysmon.cpu_temperature_c() is None
    assert sysmon.throttled_flags() is None
    zone = tmp_path / "temp"
    zone.write_text("51234\n")
    monkeypatch.setattr(sysmon, "THERMAL_ZONE", zone)
    assert sysmon.cpu_temperature_c() == pytest.approx(51.234)
