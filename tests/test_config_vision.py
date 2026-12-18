"""Stage 3 configuration: vision sources, quality gate, models, overlays."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from config import ConfigError, deep_merge, load_config, parse_config

from .conftest import ROOT, default_raw

WILDLIFE = ROOT / "configs" / "wildlife.toml"


def wildlife_raw(**sections: dict[str, Any]) -> dict[str, Any]:
    with WILDLIFE.open("rb") as fh:
        raw = deep_merge(default_raw(), tomllib.load(fh))
    for name, values in sections.items():
        raw = deep_merge(raw, {name: values})
    return raw


def test_default_vision_is_mock_without_models() -> None:
    cfg = load_config()
    v = cfg.vision
    assert (v.source, v.detector) == ("mock", "none")
    assert not v.wildlife_model.enabled and not v.human_model.enabled
    assert v.quality.enabled and not v.quality.validated
    assert (v.camera.width, v.camera.height, v.camera.sensor_width, v.camera.sensor_height) == (
        820, 616, 1640, 1232)


def test_wildlife_overlay_matches_model_metadata() -> None:
    cfg = load_config(WILDLIFE)
    m = cfg.vision.wildlife_model
    assert m.expected_classes == {0: "Badger", 1: "Bear", 2: "Boar", 3: "Hedgehog", 4: "Marten"}
    assert m.label_map["Boar"] == "wild_boar"
    assert sorted(cfg.deterrence.species) == ["badger", "bear", "hedgehog", "marten", "wild_boar"]
    assert all(p.allowed and not p.validated for p in cfg.deterrence.species.values())
    assert cfg.deterrence.enabled is False  # overlay never enables deterrence
    h = cfg.vision.human_model
    assert h.enabled and (h.person_class_id, h.person_class_name, h.mode) == (0, "person", "always")
    assert cfg.vision.human_detection_validated is False


def test_overlays_and_overrides_merge_in_order(tmp_path: Path) -> None:
    local = tmp_path / "local.toml"
    local.write_text('[controller]\ncooldown_s = 7.0\n[vision.video]\nloop = false\n', encoding="utf-8")
    cfg = load_config(WILDLIFE, local, overrides={"vision": {"source": "video", "video": {"path": "a.mp4"}}})
    assert cfg.controller.cooldown_s == 7.0
    assert cfg.vision.video.loop is False and cfg.vision.video.path == "a.mp4"
    assert cfg.vision.detector == "yolo"  # from the first overlay
    assert cfg.pir.pin == 27  # untouched defaults
    assert "local.toml" in cfg.source


def test_deep_merge_does_not_mutate_inputs() -> None:
    base = {"a": {"b": 1, "c": [1]}}
    out = deep_merge(base, {"a": {"b": 2}})
    assert out == {"a": {"b": 2, "c": [1]}} and base == {"a": {"b": 1, "c": [1]}}


@pytest.mark.parametrize(
    "sections, message",
    [
        ({"vision": {"source": "video"}}, "video.path"),
        ({"vision": {"source": "images"}}, "images.directory"),
        ({"vision": {"detector": "ssd"}}, "vision.detector"),
        ({"vision": {"wildlife_model": {"enabled": False}}}, "requires vision.wildlife_model"),
        ({"vision": {"wildlife_model": {"imgsz": 650}}}, "multiple of 32"),
        ({"vision": {"wildlife_model": {"conf": 0.7}}}, "must not exceed species"),
        ({"vision": {"wildlife_model": {"label_map": {"Badger": "person"}}}}, "human labels"),
        ({"vision": {"wildlife_model": {"label_map": {"Cat": "cat"}}}}, "not in expected_classes"),
        ({"vision": {"wildlife_model": {"expected_classes": {"x": "Badger"}}}}, "class ids"),
        ({"vision": {"wildlife_model": {"path": ""}}}, "path is required"),
        ({"vision": {"human_model": {"conf": 0.5}}}, "human_min_confidence"),
        ({"vision": {"human_model": {"label": "human"}}}, "human_labels"),
        ({"vision": {"human_model": {"mode": "never"}}}, "mode"),
        ({"vision": {"human_model": {"mode": "gated", "gate_hold_s": 1.0}}}, "gate_hold_s"),
        ({"vision": {"camera": {"sensor_width": 1000}}}, "IMX219 mode"),
        ({"vision": {"camera": {"fps": 200.0}}}, "fps"),
        ({"vision": {"camera": {"exposure": 1}}}, "unknown key"),
        ({"vision": {"quality": {"min_mean_luma": 250.0}}}, "min_mean_luma"),
        ({"vision": {"quality": {"max_frame_age_s": 0.0}}}, "max_frame_age_s"),
    ],
)
def test_invalid_vision_values_rejected(sections, message) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError, match=message):
        parse_config(wildlife_raw(**sections))


def test_species_must_be_produced_by_model() -> None:
    raw = wildlife_raw()
    raw["deterrence"]["species"]["fox"] = {"allowed": True, "light_s": 1.0}
    with pytest.raises(ConfigError, match="not produced by the model"):
        parse_config(raw)


def test_label_map_must_cover_every_model_class() -> None:
    raw = wildlife_raw()
    del raw["vision"]["wildlife_model"]["label_map"]["Marten"]
    with pytest.raises(ConfigError, match="missing model classes"):
        parse_config(raw)


def test_camera_source_requires_real_mode() -> None:
    with pytest.raises(ConfigError, match="system.mode"):
        parse_config(wildlife_raw(vision={"source": "camera"}))
    cfg = parse_config(wildlife_raw(vision={"source": "camera"}, system={"mode": "real"}))
    assert cfg.vision.source == "camera" and cfg.actuators_live is False  # still dry-run
