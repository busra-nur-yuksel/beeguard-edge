"""Typed, validated BeeGuard configuration loaded from TOML.

Loading a config never touches hardware. Unknown keys are rejected so that
typos cannot silently fall back to defaults.
"""

from __future__ import annotations

import copy
import math
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "configs" / "default.toml"

VALID_MODES = ("mock", "real")
VALID_PROFILES = ("prototype", "field")
VALID_SHUTDOWN_BEHAVIORS = ("hold", "release")
VALID_PIN_FACTORIES = ("lgpio", "default")
VALID_VISION_SOURCES = ("mock", "camera", "video", "images")
VALID_DETECTORS = ("none", "yolo")
VALID_HUMAN_MODES = ("always", "gated")
REQUIRED_RELAY_CHANNELS = ("light", "siren")
I2C_PINS = (2, 3)  # BCM SDA/SCL of I2C bus 1, used by the PCA9685 HAT


class ConfigError(ValueError):
    """Raised when the configuration is missing, malformed or unsafe."""


@dataclass(frozen=True)
class SystemConfig:
    mode: str = "mock"
    dry_run: bool = True
    profile: str = "prototype"
    log_level: str = "INFO"
    gpio_pin_factory: str = "lgpio"


@dataclass(frozen=True)
class PirConfig:
    name: str = "pir_main"
    pin: int = 27
    pull_down: bool = True
    debounce_s: float = 0.05
    min_event_interval_s: float = 10.0
    warmup_s: float = 10.0
    stuck_active_warn_s: float = 120.0
    poll_interval_s: float = 0.05


@dataclass(frozen=True)
class RelayChannelConfig:
    name: str
    pin: int
    max_on_s: float
    min_off_s: float = 2.0
    validated: bool = False


@dataclass(frozen=True)
class RelayConfig:
    channels: dict[str, RelayChannelConfig]
    active_low: bool = True
    watchdog_period_s: float = 0.1
    heartbeat_timeout_s: float = 2.0


@dataclass(frozen=True)
class ServoAxisConfig:
    channel: int
    min_angle_deg: float
    max_angle_deg: float
    center_angle_deg: float = 90.0
    max_speed_dps: float = 30.0
    deadband_deg: float = 0.5
    inverted: bool = False
    min_pulse_us: int = 750
    max_pulse_us: int = 2250
    actuation_range_deg: float = 180.0
    validated: bool = False


@dataclass(frozen=True)
class ServoConfig:
    pan: ServoAxisConfig
    tilt: ServoAxisConfig
    i2c_bus: int = 1
    address: int = 0x40
    frequency_hz: int = 50
    shutdown_behavior: str = "hold"
    update_interval_s: float = 0.02


@dataclass(frozen=True)
class ControllerConfig:
    loop_period_s: float = 0.05
    detecting_timeout_s: float = 15.0
    max_tracking_s: float = 60.0
    target_lost_s: float = 1.5
    cooldown_s: float = 30.0
    max_transient_errors: int = 5
    transient_window_s: float = 60.0
    max_detecting_s: float = 60.0  # absolute cap on one wake-up, even with repeated PIR events
    health_check_s: float = 5.0  # periodic hardware/software health check
    recheck_after_cooldown: bool = True  # PIR still HIGH when cooldown ends -> look again once
    # Loop timing: a full (generation-2) garbage collection scans every live
    # object and pauses ALL threads. With both YOLO models loaded (~390k objects)
    # that took ~0.1 s on a desktop and up to ~0.48 s with a larger heap, i.e.
    # close to the relay heartbeat. Freezing the startup heap removes it from scans.
    gc_freeze: bool = True
    loop_stall_warn_s: float = 0.5  # tick-to-tick gap that is logged as "loop_stall"


@dataclass(frozen=True)
class PermissionsConfig:
    """Explicit opt-ins for REAL hardware (ignored for mock / dry-run actuators).

    Each is independent: autonomous servo motion (animal aiming, search,
    homing), servo tracking of humans, automatic projector, automatic siren.
    The siren additionally needs validated human detection and a validated
    surrounding (the siren is omnidirectional, the camera is not).
    """

    servo_motion: bool = False
    human_tracking: bool = False  # follow a human with the platform (also needs servo_motion)
    light: bool = False
    siren: bool = False
    siren_environment_validated: bool = False


@dataclass(frozen=True)
class HumanSafetyConfig:
    """Behaviour when a human is detected (user decision, 19 Dec 2026).

    * A human alone never switches the projector or the siren on.
    * Human notification, human tracking and animal deterrence are independent.
    * Animal tracking has priority when a human and an animal are visible.
    * An output may keep running (or start) with a human in view ONLY if its
      human-safety conditions were verified (Stage 6: siren sound level and
      exposure distance, projector glare); otherwise that output is switched off.
    """

    notify: bool = True  # record human_detected / human_cleared (no positions)
    notify_min_confidence: float = 0.5  # notification threshold (safety reacts from human_min_confidence)
    track: bool = True  # follow a human when no animal is targeted (real HW: permissions.human_tracking)
    share_images: bool = False  # TRANSFER of human photos/videos to the owner (collection: media.capture_human)
    light_with_human_validated: bool = False  # Stage 6: projector safe with a human in view
    siren_with_human_validated: bool = False  # Stage 6: sound level / exposure distance verified
    light_beam_clearance: float = 0.25  # PLACEHOLDER: min. image distance human <-> boresight


@dataclass(frozen=True)
class MediaConfig:
    """Event photos and short videos (Stage 5E). All values are PLACEHOLDERS (Stage 6).

    Frames come from the vision worker (the camera's single owner); encoding runs in
    a media thread and an ffmpeg child process, never in the control loop.
    """

    enabled: bool = False
    directory: str = "state/media"
    capture_animal: bool = True
    capture_human: bool = False  # collection of human images on the device (privacy: off)
    # photo
    photo_enabled: bool = True
    photo_max_width: int = 1280  # downscale larger frames (0 = keep)
    photo_jpeg_quality: int = 85
    photo_max_kb: int = 800  # quality is lowered until the JPEG fits
    photo_window_s: float = 2.0  # pick the sharpest qualifying frame within this window
    photo_min_sharpness: float = 15.0  # Laplacian variance (small gray image); 0 = off
    # video
    video_enabled: bool = True
    pre_s: float = 5.0
    post_s: float = 15.0
    max_s: float = 30.0
    video_width: int = 640
    video_height: int = 480
    video_fps: int = 10
    video_codec: str = "libx264"  # Pi 4 hardware: "h264_v4l2m2m" (verify in Stage 6)
    video_crf: int = 28
    video_preset: str = "veryfast"
    video_threads: int = 1
    video_max_mb: float = 20.0
    ffmpeg_path: str = ""  # "" = ffmpeg on PATH, else imageio-ffmpeg if installed
    # pre-event ring buffer (JPEG-compressed frames at video size)
    buffer_jpeg_quality: int = 80
    buffer_max_mb: float = 16.0
    frame_queue: int = 8  # worker -> media thread hand-off (frames dropped when full)
    # limits
    min_interval_s: float = 60.0  # no new media session of the same kind sooner
    max_events_per_hour: int = 12
    max_storage_mb: float = 500.0
    min_free_disk_mb: float = 500.0
    retention_animal_days: float = 30.0
    retention_human_days: float = 7.0
    keep_uploaded: bool = False  # delete local files once the backend has them


@dataclass(frozen=True)
class BridgeConfig:
    """Cloud bridge (separate process, bridge_main.py) -> BeeGuard backend device API.

    The control process never uses these settings for networking; it only writes
    the event log and the status file that the bridge reads.
    """

    enabled: bool = False
    backend_url: str = "http://localhost:8000"
    credentials_file: str = "state/bridge_credentials.json"  # {"deviceId", "deviceKey"}; never in git/logs
    queue_path: str = "state/bridge_queue.sqlite3"
    queue_max_ops: int = 5000  # bounded: oldest updates dropped first, then oldest creates
    heartbeat_interval_s: float = 30.0
    update_interval_s: float = 10.0  # min. interval of lastSeenAt updates per threat
    status_stale_s: float = 20.0  # older status file -> controller considered NOT running
    request_timeout_s: float = 10.0
    poll_interval_s: float = 1.0
    max_backoff_s: float = 600.0
    require_https: bool = False  # forced true on the field profile
    # Windows development has no NTP status: treat "unknown" as synced (never on the Pi)
    assume_clock_synced_if_unknown: bool = False
    firmware_version: str = "beeguard-firmware-0.5"
    upload_media: bool = False  # animal photos/videos -> backend (human media: human_safety.share_images)
    media_retry_limit: int = 12  # give up a media upload after this many failed attempts


@dataclass(frozen=True)
class PersistenceConfig:
    """Small state file so welfare limits survive restarts (activations, cooldown)."""

    enabled: bool = True
    state_file: str = "state/beeguard_state.json"


@dataclass(frozen=True)
class TelemetryConfig:
    device_id: str = "beeguard-prototype"
    outbox_size: int = 200  # bounded in-process queue of status messages (drop-oldest)
    status_file: str = "state/status.json"  # periodic snapshot for the cloud bridge ("" = off)
    status_interval_s: float = 5.0  # written in every state, incl. IDLE and FAULT


@dataclass(frozen=True)
class CameraConfig:
    """Picamera2 / IMX219 NoIR. Output is scaled by the ISP from the sensor mode."""

    width: int = 820
    height: int = 616
    fps: float = 10.0
    sensor_width: int = 1640  # 2x2 binned full-FOV IMX219 mode
    sensor_height: int = 1232
    capture_timeout_s: float = 2.0
    camera_index: int = 0
    tuning_file: str = "imx219_noir.json"  # libcamera tuning for the NoIR module ("" = default)
    max_timestamp_age_s: float = 5.0  # sensor timestamps older than this are implausible
    validated: bool = False


@dataclass(frozen=True)
class VideoConfig:
    path: str = ""
    loop: bool = True
    realtime: bool = True  # pace frames at the file's FPS


@dataclass(frozen=True)
class ImagesConfig:
    directory: str = ""
    loop: bool = True
    interval_s: float = 0.2


@dataclass(frozen=True)
class QualityConfig:
    enabled: bool = True
    max_frame_age_s: float = 0.5
    min_mean_luma: float = 25.0
    max_mean_luma: float = 245.0
    min_luma_std: float = 4.0
    min_laplacian_var: float = 30.0
    analysis_width: int = 320
    validated: bool = False


@dataclass(frozen=True)
class ModelConfig:
    enabled: bool = False
    path: str = ""
    imgsz: int = 640
    conf: float = 0.25
    iou: float = 0.45
    max_det: int = 20
    device: str = "cpu"
    expected_classes: dict[int, str] = field(default_factory=dict)
    """Exact class-id -> name table the model file must contain."""
    label_map: dict[str, str] = field(default_factory=dict)
    """Model class name -> BeeGuard label (policy key)."""


@dataclass(frozen=True)
class HumanModelConfig:
    enabled: bool = False
    path: str = ""
    imgsz: int = 640
    conf: float = 0.2
    iou: float = 0.45
    max_det: int = 20
    device: str = "cpu"
    person_class_id: int = 0
    person_class_name: str = "person"
    label: str = "person"
    mode: str = "always"  # "always" | "gated" (only when wildlife sees something)
    gate_hold_s: float = 2.0


@dataclass(frozen=True)
class VisionConfig:
    source: str = "mock"
    result_stale_s: float = 1.0
    startup_grace_s: float = 3.0
    confirm_frames: int = 3
    max_missed_frames: int = 2
    human_labels: tuple[str, ...] = ("person",)
    human_min_confidence: float = 0.25
    unknown_block_confidence: float = 0.25
    human_detection_validated: bool = False
    detector: str = "none"
    inference_threads: int = 0  # torch CPU threads; 0 = library default
    warmup: bool = True  # run one dummy inference per model at startup
    idle_probe_s: float = 30.0  # capture one frame this often while idle (0 = off)
    stall_timeout_s: float = 10.0  # a capture+inference step longer than this = stalled worker
    camera: CameraConfig = field(default_factory=CameraConfig)
    video: VideoConfig = field(default_factory=VideoConfig)
    images: ImagesConfig = field(default_factory=ImagesConfig)
    quality: QualityConfig = field(default_factory=QualityConfig)
    wildlife_model: ModelConfig = field(default_factory=ModelConfig)
    human_model: HumanModelConfig = field(default_factory=HumanModelConfig)


@dataclass(frozen=True)
class SpeciesPolicy:
    label: str
    allowed: bool = False
    min_confidence: float = 0.6
    light_s: float = 0.0
    siren_s: float = 0.0
    priority: int = 0
    validated: bool = False


@dataclass(frozen=True)
class DeterrenceConfig:
    enabled: bool = False
    max_session_s: float = 15.0
    max_activations_per_hour: int = 6
    species: dict[str, SpeciesPolicy] = field(default_factory=dict)


@dataclass(frozen=True)
class EventsConfig:
    enabled: bool = True
    directory: str = "logs"
    max_queue: int = 1000
    store_images: bool = False
    store_human_images: bool = False
    telemetry_interval_s: float = 1.0
    max_file_mb: float = 10.0  # rotate the current file beyond this size
    max_total_mb: float = 200.0  # delete the oldest files beyond this total
    retention_days: int = 30  # delete files older than this


@dataclass(frozen=True)
class TrackingConfig:
    """Multi-target association and stable target selection (normalized image units)."""

    assoc_max_dist: float = 0.15  # max center jump between frames for the same track
    max_age_s: float = 1.5  # tracks unseen this long are dropped
    weight_priority: float = 10.0  # species priority dominates the score
    weight_confidence: float = 1.0
    weight_area: float = 0.5
    weight_center: float = 0.5  # prefer the target closest to the aim point (less motion)
    switch_margin: float = 0.25  # challenger must beat the current score by this fraction
    switch_hold_frames: int = 3  # ... on this many consecutive frames
    smoothing: float = 0.5  # EMA factor for the track center (1 = no smoothing)
    cross_label: bool = True  # same animal may flicker between labels: associate by position
    motion_compensation: bool = True  # shift tracks by the platform motion between frames


@dataclass(frozen=True)
class AimingConfig:
    """Image -> pan/tilt mapping and the closed-loop aiming controller.

    All values are PLACEHOLDERS until measured on the assembled platform
    (calibrated = false). Sign convention: positive logical pan turns the
    view right, positive logical tilt turns it up, when the sign is +1.
    """

    enabled: bool = True
    calibrated: bool = False
    hfov_deg: float = 62.2  # IMX219 nominal full-FOV values (datasheet), not measured
    vfov_deg: float = 48.8
    aim_x: float = 0.5  # where the projector/siren boresight appears in the image
    aim_y: float = 0.5
    pan_sign: int = 1
    tilt_sign: int = 1
    pan_gain: float = 0.6  # fraction of the measured angle error corrected per frame
    tilt_gain: float = 0.6
    deadband_deg: float = 1.0  # errors below this cause no motion
    resume_deg: float = 2.0  # once settled, move again only beyond this (hysteresis)
    max_step_deg: float = 5.0  # max change of the commanded angle per frame
    on_target_deg: float = 3.0  # aimed when the error stays below this ...
    on_target_frames: int = 3  # ... on this many consecutive frames
    max_off_target_s: float = 1.0  # deterrence stops if aiming is lost this long
    max_pose_lag_s: float = 2.0  # older frames cannot be latency-compensated -> ignored
    servo_lag_s: float = 0.0  # real servo lags the command by this much (measure in Stage 5)
    home_on_idle: bool = True
    human_hold_s: float = 5.0  # "human present" lasts this long after the last human ...
    human_clear_frames: int = 3  # ... and until this many fresh checked frames show no human


@dataclass(frozen=True)
class SearchConfig:
    """Bounded re-search after a target is lost while TRACKING (never during deterrence)."""

    enabled: bool = True
    hold_s: float = 1.0  # first wait at the last known position
    max_offset_deg: float = 10.0  # never farther than this from the last known position
    speed_dps: float = 10.0
    timeout_s: float = 6.0


@dataclass(frozen=True)
class BeeGuardConfig:
    system: SystemConfig
    pir: PirConfig
    relay: RelayConfig
    servo: ServoConfig
    controller: ControllerConfig = field(default_factory=ControllerConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)
    deterrence: DeterrenceConfig = field(default_factory=DeterrenceConfig)
    events: EventsConfig = field(default_factory=EventsConfig)
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    permissions: PermissionsConfig = field(default_factory=PermissionsConfig)
    human_safety: HumanSafetyConfig = field(default_factory=HumanSafetyConfig)
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    persistence: PersistenceConfig = field(default_factory=PersistenceConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    aiming: AimingConfig = field(default_factory=AimingConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    source: str = field(default="<memory>", compare=False)

    @property
    def uses_real_inputs(self) -> bool:
        """Sensors (PIR) use real GPIO."""
        return self.system.mode == "real"

    @property
    def actuators_live(self) -> bool:
        """Relays and servos are physically driven."""
        return self.system.mode == "real" and not self.system.dry_run

    def unvalidated_items(self) -> list[str]:
        """Safety-relevant items not yet confirmed by physical tests."""
        items = [f"relay.channels.{c.name}" for c in self.relay.channels.values() if not c.validated]
        for axis_name, axis in (("pan", self.servo.pan), ("tilt", self.servo.tilt)):
            if not axis.validated:
                items.append(f"servo.{axis_name}")
        return items

    def unvalidated_aiming_items(self) -> list[str]:
        """Aiming calibration; only relevant while deterrence is enabled."""
        if not self.deterrence.enabled:
            return []
        return [] if self.aiming.calibrated else ["aiming.calibrated"]

    def unvalidated_policy_items(self) -> list[str]:
        """Detection/deterrence policy items not yet confirmed in the field.

        Only relevant while deterrence is enabled: a monitoring-only system
        never actuates, so it does not depend on these.
        """
        if not self.deterrence.enabled:
            return []
        items = [
            f"deterrence.species.{p.label}"
            for p in self.deterrence.species.values()
            if p.allowed and not p.validated
        ]
        if not self.vision.human_detection_validated:
            items.append("vision.human_detection_validated")
        return items


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------

_MISSING = object()


def _take(table: dict[str, Any], key: str, kind: type, where: str, default: Any = _MISSING) -> Any:
    if key not in table:
        if default is _MISSING:
            raise ConfigError(f"{where}.{key} is required")
        return default
    value = table.pop(key)
    if kind is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}.{key} must be a number, got {value!r}")
        value = float(value)
        if not math.isfinite(value):
            raise ConfigError(f"{where}.{key} must be finite")
        return value
    if kind is int and isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be an integer, got {value!r}")
    if not isinstance(value, kind):
        names = {int: "an integer", bool: "a boolean (true/false)", str: "a string"}
        raise ConfigError(f"{where}.{key} must be {names.get(kind, kind.__name__)}, got {value!r}")
    return value


def _table(raw: dict[str, Any], key: str, where: str) -> dict[str, Any]:
    value = raw.pop(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{where}.{key} must be a table")
    return dict(value)


def _no_leftovers(table: dict[str, Any], where: str) -> None:
    if table:
        raise ConfigError(f"unknown key(s) in [{where}]: {', '.join(sorted(table))}")


def _positive(value: float, name: str, allow_zero: bool = False) -> None:
    if value < 0 or (value == 0 and not allow_zero):
        raise ConfigError(f"{name} must be {'>= 0' if allow_zero else '> 0'}, got {value}")


def _bcm_pin(value: int, name: str) -> None:
    if not 0 <= value <= 27:
        raise ConfigError(f"{name} must be a BCM GPIO number 0..27, got {value}")
    if value in I2C_PINS:
        raise ConfigError(f"{name}={value} is reserved for I2C (PCA9685)")


def _parse_system(t: dict[str, Any]) -> SystemConfig:
    w = "system"
    d = SystemConfig()
    cfg = SystemConfig(
        mode=_take(t, "mode", str, w, d.mode),
        dry_run=_take(t, "dry_run", bool, w, d.dry_run),
        profile=_take(t, "profile", str, w, d.profile),
        log_level=_take(t, "log_level", str, w, d.log_level).upper(),
        gpio_pin_factory=_take(t, "gpio_pin_factory", str, w, d.gpio_pin_factory),
    )
    _no_leftovers(t, w)
    if cfg.mode not in VALID_MODES:
        raise ConfigError(f"system.mode must be one of {VALID_MODES}")
    if cfg.profile not in VALID_PROFILES:
        raise ConfigError(f"system.profile must be one of {VALID_PROFILES}")
    if cfg.gpio_pin_factory not in VALID_PIN_FACTORIES:
        raise ConfigError(f"system.gpio_pin_factory must be one of {VALID_PIN_FACTORIES}")
    if cfg.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ConfigError(f"system.log_level invalid: {cfg.log_level}")
    return cfg


def _parse_pir(t: dict[str, Any]) -> PirConfig:
    w = "pir"
    d = PirConfig()
    cfg = PirConfig(
        name=_take(t, "name", str, w, d.name),
        pin=_take(t, "pin", int, w, d.pin),
        pull_down=_take(t, "pull_down", bool, w, d.pull_down),
        debounce_s=_take(t, "debounce_s", float, w, d.debounce_s),
        min_event_interval_s=_take(t, "min_event_interval_s", float, w, d.min_event_interval_s),
        warmup_s=_take(t, "warmup_s", float, w, d.warmup_s),
        stuck_active_warn_s=_take(t, "stuck_active_warn_s", float, w, d.stuck_active_warn_s),
        poll_interval_s=_take(t, "poll_interval_s", float, w, d.poll_interval_s),
    )
    _no_leftovers(t, w)
    _bcm_pin(cfg.pin, "pir.pin")
    for name in ("debounce_s", "min_event_interval_s", "warmup_s"):
        _positive(getattr(cfg, name), f"pir.{name}", allow_zero=True)
    _positive(cfg.stuck_active_warn_s, "pir.stuck_active_warn_s")
    _positive(cfg.poll_interval_s, "pir.poll_interval_s")
    return cfg


def _parse_relay(t: dict[str, Any]) -> RelayConfig:
    w = "relay"
    raw_channels = _table(t, "channels", w)
    channels: dict[str, RelayChannelConfig] = {}
    for name, ch_raw in raw_channels.items():
        cw = f"relay.channels.{name}"
        if not isinstance(ch_raw, dict):
            raise ConfigError(f"{cw} must be a table")
        ch = dict(ch_raw)
        channel = RelayChannelConfig(
            name=name,
            pin=_take(ch, "pin", int, cw),
            max_on_s=_take(ch, "max_on_s", float, cw),
            min_off_s=_take(ch, "min_off_s", float, cw, 2.0),
            validated=_take(ch, "validated", bool, cw, False),
        )
        _no_leftovers(ch, cw)
        _bcm_pin(channel.pin, f"{cw}.pin")
        _positive(channel.max_on_s, f"{cw}.max_on_s")
        _positive(channel.min_off_s, f"{cw}.min_off_s", allow_zero=True)
        channels[name] = channel
    missing = [c for c in REQUIRED_RELAY_CHANNELS if c not in channels]
    if missing:
        raise ConfigError(f"relay.channels missing: {', '.join(missing)}")
    cfg = RelayConfig(
        channels=channels,
        active_low=_take(t, "active_low", bool, w, True),
        watchdog_period_s=_take(t, "watchdog_period_s", float, w, 0.1),
        heartbeat_timeout_s=_take(t, "heartbeat_timeout_s", float, w, 2.0),
    )
    _no_leftovers(t, w)
    _positive(cfg.watchdog_period_s, "relay.watchdog_period_s")
    _positive(cfg.heartbeat_timeout_s, "relay.heartbeat_timeout_s", allow_zero=True)
    if cfg.watchdog_period_s > min(c.max_on_s for c in channels.values()):
        raise ConfigError("relay.watchdog_period_s must not exceed the smallest max_on_s")
    return cfg


def _parse_axis(t: dict[str, Any], where: str) -> ServoAxisConfig:
    cfg = ServoAxisConfig(
        channel=_take(t, "channel", int, where),
        min_angle_deg=_take(t, "min_angle_deg", float, where),
        max_angle_deg=_take(t, "max_angle_deg", float, where),
        center_angle_deg=_take(t, "center_angle_deg", float, where, 90.0),
        max_speed_dps=_take(t, "max_speed_dps", float, where, 30.0),
        deadband_deg=_take(t, "deadband_deg", float, where, 0.5),
        inverted=_take(t, "inverted", bool, where, False),
        min_pulse_us=_take(t, "min_pulse_us", int, where, 750),
        max_pulse_us=_take(t, "max_pulse_us", int, where, 2250),
        actuation_range_deg=_take(t, "actuation_range_deg", float, where, 180.0),
        validated=_take(t, "validated", bool, where, False),
    )
    _no_leftovers(t, where)
    if not 0 <= cfg.channel <= 15:
        raise ConfigError(f"{where}.channel must be 0..15")
    _positive(cfg.actuation_range_deg, f"{where}.actuation_range_deg")
    if not 0 <= cfg.min_angle_deg < cfg.max_angle_deg <= cfg.actuation_range_deg:
        raise ConfigError(f"{where}: need 0 <= min_angle_deg < max_angle_deg <= actuation_range_deg")
    if not cfg.min_angle_deg <= cfg.center_angle_deg <= cfg.max_angle_deg:
        raise ConfigError(f"{where}.center_angle_deg must lie within [min_angle_deg, max_angle_deg]")
    _positive(cfg.max_speed_dps, f"{where}.max_speed_dps")
    _positive(cfg.deadband_deg, f"{where}.deadband_deg", allow_zero=True)
    if not 0 < cfg.min_pulse_us < cfg.max_pulse_us:
        raise ConfigError(f"{where}: need 0 < min_pulse_us < max_pulse_us")
    return cfg


def _parse_servo(t: dict[str, Any]) -> ServoConfig:
    w = "servo"
    pan = _parse_axis(_table(t, "pan", w), "servo.pan")
    tilt = _parse_axis(_table(t, "tilt", w), "servo.tilt")
    cfg = ServoConfig(
        pan=pan,
        tilt=tilt,
        i2c_bus=_take(t, "i2c_bus", int, w, 1),
        address=_take(t, "address", int, w, 0x40),
        frequency_hz=_take(t, "frequency_hz", int, w, 50),
        shutdown_behavior=_take(t, "shutdown_behavior", str, w, "hold"),
        update_interval_s=_take(t, "update_interval_s", float, w, 0.02),
    )
    _no_leftovers(t, w)
    if pan.channel == tilt.channel:
        raise ConfigError("servo.pan.channel and servo.tilt.channel must differ")
    if not 0x03 <= cfg.address <= 0x77:
        raise ConfigError("servo.address must be a 7-bit I2C address")
    if not 24 <= cfg.frequency_hz <= 1526:
        raise ConfigError("servo.frequency_hz outside the PCA9685 range 24..1526")
    if cfg.shutdown_behavior not in VALID_SHUTDOWN_BEHAVIORS:
        raise ConfigError(f"servo.shutdown_behavior must be one of {VALID_SHUTDOWN_BEHAVIORS}")
    _positive(cfg.update_interval_s, "servo.update_interval_s")
    return cfg


def _fraction(value: float, name: str) -> None:
    if not 0.0 < value <= 1.0:
        raise ConfigError(f"{name} must be in (0, 1], got {value}")


def _parse_controller(t: dict[str, Any]) -> ControllerConfig:
    w = "controller"
    d = ControllerConfig()
    cfg = ControllerConfig(
        loop_period_s=_take(t, "loop_period_s", float, w, d.loop_period_s),
        detecting_timeout_s=_take(t, "detecting_timeout_s", float, w, d.detecting_timeout_s),
        max_tracking_s=_take(t, "max_tracking_s", float, w, d.max_tracking_s),
        target_lost_s=_take(t, "target_lost_s", float, w, d.target_lost_s),
        cooldown_s=_take(t, "cooldown_s", float, w, d.cooldown_s),
        max_transient_errors=_take(t, "max_transient_errors", int, w, d.max_transient_errors),
        transient_window_s=_take(t, "transient_window_s", float, w, d.transient_window_s),
        max_detecting_s=_take(t, "max_detecting_s", float, w, d.max_detecting_s),
        health_check_s=_take(t, "health_check_s", float, w, d.health_check_s),
        recheck_after_cooldown=_take(t, "recheck_after_cooldown", bool, w, d.recheck_after_cooldown),
        gc_freeze=_take(t, "gc_freeze", bool, w, d.gc_freeze),
        loop_stall_warn_s=_take(t, "loop_stall_warn_s", float, w, d.loop_stall_warn_s),
    )
    _no_leftovers(t, w)
    if cfg.max_detecting_s < cfg.detecting_timeout_s:
        raise ConfigError("controller.max_detecting_s must be >= detecting_timeout_s")
    for name in ("loop_period_s", "detecting_timeout_s", "max_tracking_s", "target_lost_s",
                 "transient_window_s", "health_check_s", "loop_stall_warn_s"):
        _positive(getattr(cfg, name), f"controller.{name}")
    _positive(cfg.cooldown_s, "controller.cooldown_s", allow_zero=True)
    if cfg.max_transient_errors < 1:
        raise ConfigError("controller.max_transient_errors must be >= 1")
    return cfg


_KINDS = {"int": int, "float": float, "bool": bool, "str": str}


def _parse_flat(t: dict[str, Any], cls: type, where: str, **extra: Any) -> Any:
    """Parse a table into a dataclass whose fields are int/float/bool/str."""
    values: dict[str, Any] = dict(extra)
    defaults = cls()
    for f in fields(cls):
        if f.name in extra:
            continue
        kind = _KINDS.get(str(f.type))
        if kind is None:
            raise TypeError(f"_parse_flat cannot handle {cls.__name__}.{f.name}: {f.type}")
        values[f.name] = _take(t, f.name, kind, where, getattr(defaults, f.name))
    _no_leftovers(t, where)
    return cls(**values)


def _str_table(t: dict[str, Any], key: str, where: str) -> dict[str, str]:
    raw = _table(t, key, where)
    if not all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in raw.items()):
        raise ConfigError(f"{where}.{key} must map non-empty strings to non-empty strings")
    return raw


def _check_model_common(cfg: ModelConfig | HumanModelConfig, where: str) -> None:
    if cfg.enabled and not cfg.path:
        raise ConfigError(f"{where}.path is required when enabled")
    if not 32 <= cfg.imgsz <= 1920 or cfg.imgsz % 32:
        raise ConfigError(f"{where}.imgsz must be a multiple of 32 in 32..1920")
    _fraction(cfg.conf, f"{where}.conf")
    _fraction(cfg.iou, f"{where}.iou")
    if cfg.max_det < 1:
        raise ConfigError(f"{where}.max_det must be >= 1")


def _parse_wildlife_model(t: dict[str, Any]) -> ModelConfig:
    w = "vision.wildlife_model"
    raw_classes = _str_table(t, "expected_classes", w)
    try:
        classes = {int(k): v for k, v in raw_classes.items()}
    except ValueError as exc:
        raise ConfigError(f"{w}.expected_classes keys must be class ids, e.g. \"0\"") from exc
    label_map = _str_table(t, "label_map", w)
    cfg = _parse_flat(t, ModelConfig, w, expected_classes=classes, label_map=label_map)
    _check_model_common(cfg, w)
    if cfg.enabled:
        if not classes:
            raise ConfigError(f"{w}.expected_classes is required when enabled")
        unmapped = sorted(set(classes.values()) - set(label_map))
        if unmapped:
            raise ConfigError(f"{w}.label_map missing model classes: {unmapped}")
        extra = sorted(set(label_map) - set(classes.values()))
        if extra:
            raise ConfigError(f"{w}.label_map has names not in expected_classes: {extra}")
    return cfg


def _parse_human_model(t: dict[str, Any]) -> HumanModelConfig:
    w = "vision.human_model"
    cfg = _parse_flat(t, HumanModelConfig, w)
    _check_model_common(cfg, w)
    if cfg.mode not in VALID_HUMAN_MODES:
        raise ConfigError(f"{w}.mode must be one of {VALID_HUMAN_MODES}")
    _positive(cfg.gate_hold_s, f"{w}.gate_hold_s")
    return cfg


def _parse_vision(t: dict[str, Any]) -> VisionConfig:
    w = "vision"
    d = VisionConfig()
    camera = _parse_flat(_table(t, "camera", w), CameraConfig, "vision.camera")
    video = _parse_flat(_table(t, "video", w), VideoConfig, "vision.video")
    images = _parse_flat(_table(t, "images", w), ImagesConfig, "vision.images")
    quality = _parse_flat(_table(t, "quality", w), QualityConfig, "vision.quality")
    wildlife = _parse_wildlife_model(_table(t, "wildlife_model", w))
    human = _parse_human_model(_table(t, "human_model", w))
    labels = _take(t, "human_labels", list, w, list(d.human_labels))
    if not all(isinstance(x, str) and x for x in labels):
        raise ConfigError("vision.human_labels must be a list of non-empty strings")
    cfg = VisionConfig(
        source=_take(t, "source", str, w, d.source),
        result_stale_s=_take(t, "result_stale_s", float, w, d.result_stale_s),
        startup_grace_s=_take(t, "startup_grace_s", float, w, d.startup_grace_s),
        confirm_frames=_take(t, "confirm_frames", int, w, d.confirm_frames),
        max_missed_frames=_take(t, "max_missed_frames", int, w, d.max_missed_frames),
        human_labels=tuple(labels),
        human_min_confidence=_take(t, "human_min_confidence", float, w, d.human_min_confidence),
        unknown_block_confidence=_take(
            t, "unknown_block_confidence", float, w, d.unknown_block_confidence
        ),
        human_detection_validated=_take(
            t, "human_detection_validated", bool, w, d.human_detection_validated
        ),
        detector=_take(t, "detector", str, w, d.detector),
        inference_threads=_take(t, "inference_threads", int, w, d.inference_threads),
        warmup=_take(t, "warmup", bool, w, d.warmup),
        idle_probe_s=_take(t, "idle_probe_s", float, w, d.idle_probe_s),
        stall_timeout_s=_take(t, "stall_timeout_s", float, w, d.stall_timeout_s),
        camera=camera,
        video=video,
        images=images,
        quality=quality,
        wildlife_model=wildlife,
        human_model=human,
    )
    _no_leftovers(t, w)
    if cfg.source not in VALID_VISION_SOURCES:
        raise ConfigError(f"vision.source must be one of {VALID_VISION_SOURCES}")
    if cfg.detector not in VALID_DETECTORS:
        raise ConfigError(f"vision.detector must be one of {VALID_DETECTORS}")
    _positive(cfg.idle_probe_s, "vision.idle_probe_s", allow_zero=True)
    _positive(cfg.stall_timeout_s, "vision.stall_timeout_s")
    if not 0 <= cfg.inference_threads <= 64:
        raise ConfigError("vision.inference_threads must be within 0..64 (0 = default)")
    if cfg.source == "video" and not video.path:
        raise ConfigError("vision.source 'video' requires vision.video.path")
    if cfg.source == "images" and not images.directory:
        raise ConfigError("vision.source 'images' requires vision.images.directory")
    if cfg.detector == "yolo" and not wildlife.enabled:
        raise ConfigError("vision.detector 'yolo' requires vision.wildlife_model.enabled")
    _check_camera(camera)
    _check_quality(quality)
    _positive(images.interval_s, "vision.images.interval_s", allow_zero=True)
    _positive(cfg.result_stale_s, "vision.result_stale_s")
    _positive(cfg.startup_grace_s, "vision.startup_grace_s", allow_zero=True)
    if cfg.confirm_frames < 2:
        raise ConfigError("vision.confirm_frames must be >= 2 (never deter on a single frame)")
    if cfg.max_missed_frames < 0:
        raise ConfigError("vision.max_missed_frames must be >= 0")
    _fraction(cfg.human_min_confidence, "vision.human_min_confidence")
    _fraction(cfg.unknown_block_confidence, "vision.unknown_block_confidence")
    return cfg


def _check_camera(c: CameraConfig) -> None:
    w = "vision.camera"
    _positive(c.max_timestamp_age_s, f"{w}.max_timestamp_age_s")
    if not (64 <= c.width <= 3280 and 64 <= c.height <= 2464):
        raise ConfigError(f"{w}: width/height outside the IMX219 range")
    if not (c.sensor_width, c.sensor_height) in ((1640, 1232), (1920, 1080), (3280, 2464), (640, 480)):
        raise ConfigError(f"{w}: sensor_width/height must be an IMX219 mode")
    if not 0.5 <= c.fps <= 90:
        raise ConfigError(f"{w}.fps must be within 0.5..90")
    _positive(c.capture_timeout_s, f"{w}.capture_timeout_s")
    if c.camera_index < 0:
        raise ConfigError(f"{w}.camera_index must be >= 0")


def _check_quality(q: QualityConfig) -> None:
    w = "vision.quality"
    _positive(q.max_frame_age_s, f"{w}.max_frame_age_s")
    if not 0 <= q.min_mean_luma < q.max_mean_luma <= 255:
        raise ConfigError(f"{w}: need 0 <= min_mean_luma < max_mean_luma <= 255")
    _positive(q.min_luma_std, f"{w}.min_luma_std", allow_zero=True)
    _positive(q.min_laplacian_var, f"{w}.min_laplacian_var", allow_zero=True)
    if not 32 <= q.analysis_width <= 1920:
        raise ConfigError(f"{w}.analysis_width must be within 32..1920")


def _parse_deterrence(t: dict[str, Any]) -> DeterrenceConfig:
    w = "deterrence"
    raw_species = _table(t, "species", w)
    species: dict[str, SpeciesPolicy] = {}
    for label, sp_raw in raw_species.items():
        sw = f"deterrence.species.{label}"
        if not isinstance(sp_raw, dict):
            raise ConfigError(f"{sw} must be a table")
        sp = dict(sp_raw)
        policy = SpeciesPolicy(
            label=label,
            allowed=_take(sp, "allowed", bool, sw, False),
            min_confidence=_take(sp, "min_confidence", float, sw, 0.6),
            light_s=_take(sp, "light_s", float, sw, 0.0),
            siren_s=_take(sp, "siren_s", float, sw, 0.0),
            priority=_take(sp, "priority", int, sw, 0),
            validated=_take(sp, "validated", bool, sw, False),
        )
        _no_leftovers(sp, sw)
        _fraction(policy.min_confidence, f"{sw}.min_confidence")
        _positive(policy.light_s, f"{sw}.light_s", allow_zero=True)
        _positive(policy.siren_s, f"{sw}.siren_s", allow_zero=True)
        if policy.allowed and policy.light_s == 0 and policy.siren_s == 0:
            raise ConfigError(f"{sw}: allowed species needs light_s or siren_s > 0")
        species[label] = policy
    cfg = DeterrenceConfig(
        enabled=_take(t, "enabled", bool, w, False),
        max_session_s=_take(t, "max_session_s", float, w, 15.0),
        max_activations_per_hour=_take(t, "max_activations_per_hour", int, w, 6),
        species=species,
    )
    _no_leftovers(t, w)
    _positive(cfg.max_session_s, "deterrence.max_session_s")
    if cfg.max_activations_per_hour < 1:
        raise ConfigError("deterrence.max_activations_per_hour must be >= 1")
    return cfg


def _parse_events(t: dict[str, Any]) -> EventsConfig:
    w = "events"
    d = EventsConfig()
    cfg = EventsConfig(
        enabled=_take(t, "enabled", bool, w, d.enabled),
        directory=_take(t, "directory", str, w, d.directory),
        max_queue=_take(t, "max_queue", int, w, d.max_queue),
        store_images=_take(t, "store_images", bool, w, d.store_images),
        store_human_images=_take(t, "store_human_images", bool, w, d.store_human_images),
        telemetry_interval_s=_take(t, "telemetry_interval_s", float, w, d.telemetry_interval_s),
        max_file_mb=_take(t, "max_file_mb", float, w, d.max_file_mb),
        max_total_mb=_take(t, "max_total_mb", float, w, d.max_total_mb),
        retention_days=_take(t, "retention_days", int, w, d.retention_days),
    )
    _no_leftovers(t, w)
    _positive(cfg.telemetry_interval_s, "events.telemetry_interval_s")
    _positive(cfg.max_file_mb, "events.max_file_mb")
    if cfg.max_total_mb < cfg.max_file_mb:
        raise ConfigError("events.max_total_mb must be >= events.max_file_mb")
    if cfg.retention_days < 1:
        raise ConfigError("events.retention_days must be >= 1")
    if cfg.max_queue < 10:
        raise ConfigError("events.max_queue must be >= 10")
    if cfg.store_images or cfg.store_human_images:
        raise ConfigError("events.store_images / store_human_images are not implemented yet")
    return cfg


def _parse_permissions(t: dict[str, Any]) -> PermissionsConfig:
    return _parse_flat(t, PermissionsConfig, "permissions")


def _parse_human_safety(t: dict[str, Any]) -> HumanSafetyConfig:
    cfg = _parse_flat(t, HumanSafetyConfig, "human_safety")
    if not 0.0 < cfg.notify_min_confidence <= 1.0:
        raise ConfigError("human_safety.notify_min_confidence must be in (0, 1]")
    if not 0.0 < cfg.light_beam_clearance <= 1.0:
        raise ConfigError("human_safety.light_beam_clearance must be in (0, 1]")
    return cfg


def _parse_media(t: dict[str, Any]) -> MediaConfig:
    cfg = _parse_flat(t, MediaConfig, "media")
    if not cfg.directory:
        raise ConfigError("media.directory is required")
    for name in ("photo_window_s", "post_s", "max_s", "video_max_mb", "buffer_max_mb",
                 "max_storage_mb", "retention_animal_days", "retention_human_days"):
        _positive(getattr(cfg, name), f"media.{name}")
    for name in ("pre_s", "min_interval_s", "min_free_disk_mb", "photo_min_sharpness"):
        _positive(getattr(cfg, name), f"media.{name}", allow_zero=True)
    if cfg.pre_s + cfg.post_s > cfg.max_s:
        raise ConfigError("media.pre_s + media.post_s must be <= media.max_s")
    if not 1 <= cfg.video_fps <= 30:
        raise ConfigError("media.video_fps must be 1..30")
    for name in ("photo_jpeg_quality", "buffer_jpeg_quality"):
        if not 10 <= getattr(cfg, name) <= 100:
            raise ConfigError(f"media.{name} must be 10..100")
    if cfg.video_width < 160 or cfg.video_height < 120 or cfg.video_width % 2 or cfg.video_height % 2:
        raise ConfigError("media.video_width/height must be even and at least 160x120")
    if not 0 <= cfg.video_crf <= 51 or cfg.video_threads < 1 or cfg.frame_queue < 1:
        raise ConfigError("media.video_crf 0..51, video_threads >= 1, frame_queue >= 1")
    if cfg.max_events_per_hour < 1 or cfg.photo_max_kb < 20:
        raise ConfigError("media.max_events_per_hour >= 1, photo_max_kb >= 20")
    return cfg


def _parse_bridge(t: dict[str, Any]) -> BridgeConfig:
    cfg = _parse_flat(t, BridgeConfig, "bridge")
    if not cfg.backend_url.startswith(("http://", "https://")):
        raise ConfigError("bridge.backend_url must start with http:// or https://")
    if cfg.require_https and not cfg.backend_url.startswith("https://"):
        raise ConfigError("bridge.backend_url must use https (bridge.require_https)")
    if cfg.queue_max_ops < 10:
        raise ConfigError("bridge.queue_max_ops must be >= 10")
    for name in ("heartbeat_interval_s", "update_interval_s", "status_stale_s", "request_timeout_s",
                 "poll_interval_s", "max_backoff_s"):
        _positive(getattr(cfg, name), f"bridge.{name}")
    return cfg


def _parse_persistence(t: dict[str, Any]) -> PersistenceConfig:
    cfg = _parse_flat(t, PersistenceConfig, "persistence")
    if cfg.enabled and not cfg.state_file:
        raise ConfigError("persistence.state_file is required when enabled")
    return cfg


def _parse_telemetry(t: dict[str, Any]) -> TelemetryConfig:
    cfg = _parse_flat(t, TelemetryConfig, "telemetry")
    if not cfg.device_id or len(cfg.device_id) > 64:
        raise ConfigError("telemetry.device_id must be 1..64 characters")
    if cfg.outbox_size < 1:
        raise ConfigError("telemetry.outbox_size must be >= 1")
    _positive(cfg.status_interval_s, "telemetry.status_interval_s")
    return cfg


def _parse_tracking(t: dict[str, Any]) -> TrackingConfig:
    w = "tracking"
    cfg = _parse_flat(t, TrackingConfig, w)
    if not 0 < cfg.assoc_max_dist <= 1:
        raise ConfigError(f"{w}.assoc_max_dist must be in (0, 1]")
    _positive(cfg.max_age_s, f"{w}.max_age_s")
    for name in ("weight_priority", "weight_confidence", "weight_area", "weight_center", "switch_margin"):
        _positive(getattr(cfg, name), f"{w}.{name}", allow_zero=True)
    if cfg.switch_hold_frames < 1:
        raise ConfigError(f"{w}.switch_hold_frames must be >= 1")
    _fraction(cfg.smoothing, f"{w}.smoothing")
    return cfg


def _parse_aiming(t: dict[str, Any]) -> AimingConfig:
    w = "aiming"
    cfg = _parse_flat(t, AimingConfig, w)
    for name in ("hfov_deg", "vfov_deg"):
        if not 5.0 <= getattr(cfg, name) <= 170.0:
            raise ConfigError(f"{w}.{name} must be within 5..170")
    for name in ("aim_x", "aim_y"):
        if not 0.0 <= getattr(cfg, name) <= 1.0:
            raise ConfigError(f"{w}.{name} must be within 0..1")
    if cfg.pan_sign not in (-1, 1) or cfg.tilt_sign not in (-1, 1):
        raise ConfigError(f"{w}.pan_sign / tilt_sign must be +1 or -1")
    for name in ("pan_gain", "tilt_gain"):
        if not 0.0 < getattr(cfg, name) <= 1.0:
            raise ConfigError(f"{w}.{name} must be in (0, 1] (no overshoot by design)")
    _positive(cfg.deadband_deg, f"{w}.deadband_deg", allow_zero=True)
    if cfg.resume_deg < cfg.deadband_deg:
        raise ConfigError(f"{w}.resume_deg must be >= deadband_deg")
    if cfg.resume_deg >= cfg.on_target_deg:
        raise ConfigError(f"{w}.resume_deg must be < on_target_deg (correct before losing aim)")
    _positive(cfg.max_step_deg, f"{w}.max_step_deg")
    if cfg.on_target_frames < 1:
        raise ConfigError(f"{w}.on_target_frames must be >= 1")
    _positive(cfg.max_off_target_s, f"{w}.max_off_target_s")
    _positive(cfg.max_pose_lag_s, f"{w}.max_pose_lag_s")
    if not 0.0 <= cfg.servo_lag_s <= 1.0:
        raise ConfigError(f"{w}.servo_lag_s must be within 0..1 s")
    _positive(cfg.human_hold_s, f"{w}.human_hold_s", allow_zero=True)
    if cfg.human_clear_frames < 1:
        raise ConfigError(f"{w}.human_clear_frames must be >= 1")
    return cfg


def _parse_search(t: dict[str, Any]) -> SearchConfig:
    w = "search"
    cfg = _parse_flat(t, SearchConfig, w)
    _positive(cfg.hold_s, f"{w}.hold_s", allow_zero=True)
    _positive(cfg.max_offset_deg, f"{w}.max_offset_deg", allow_zero=True)
    _positive(cfg.speed_dps, f"{w}.speed_dps")
    _positive(cfg.timeout_s, f"{w}.timeout_s")
    return cfg


def _cross_check(cfg: BeeGuardConfig) -> None:
    pins = [cfg.pir.pin] + [c.pin for c in cfg.relay.channels.values()]
    if len(pins) != len(set(pins)):
        raise ConfigError(f"GPIO pins must be unique, got {pins}")

    humans = set(cfg.vision.human_labels)
    light_max = cfg.relay.channels["light"].max_on_s
    siren_max = cfg.relay.channels["siren"].max_on_s
    for p in cfg.deterrence.species.values():
        w = f"deterrence.species.{p.label}"
        if p.label in humans:
            raise ConfigError(f"{w}: a human label can never be a deterrence target")
        if p.light_s > light_max or p.siren_s > siren_max:
            raise ConfigError(f"{w}: light_s/siren_s exceed relay max_on_s")
        if max(p.light_s, p.siren_s) > cfg.deterrence.max_session_s:
            raise ConfigError(f"{w}: durations exceed deterrence.max_session_s")
        if p.allowed and p.min_confidence < cfg.vision.human_min_confidence:
            raise ConfigError(f"{w}.min_confidence must be >= vision.human_min_confidence")
    v = cfg.vision
    if v.source == "camera" and cfg.system.mode != "real":
        raise ConfigError("vision.source 'camera' requires system.mode = 'real' (mock never touches hardware)")
    if v.detector == "yolo":
        model_labels = set(v.wildlife_model.label_map.values())
        clash = sorted(model_labels & humans)
        if clash:
            raise ConfigError(f"vision.wildlife_model.label_map maps to human labels: {clash}")
        missing = sorted(set(cfg.deterrence.species) - model_labels)
        if missing:
            raise ConfigError(f"deterrence.species not produced by the model: {missing}")
        min_species = min(
            (p.min_confidence for p in cfg.deterrence.species.values() if p.allowed), default=1.0
        )
        if v.wildlife_model.conf > min(min_species, v.unknown_block_confidence):
            raise ConfigError(
                "vision.wildlife_model.conf must not exceed species min_confidence "
                "or vision.unknown_block_confidence"
            )
    if v.human_model.enabled:
        if v.human_model.label not in humans:
            raise ConfigError("vision.human_model.label must be listed in vision.human_labels")
        if v.human_model.conf > v.human_min_confidence:
            raise ConfigError("vision.human_model.conf must not exceed vision.human_min_confidence")
        if v.human_model.mode == "gated" and v.human_model.gate_hold_s < cfg.controller.target_lost_s:
            raise ConfigError("vision.human_model.gate_hold_s must be >= controller.target_lost_s")
    if cfg.aiming.max_off_target_s > cfg.deterrence.max_session_s:
        raise ConfigError("aiming.max_off_target_s must not exceed deterrence.max_session_s")
    if (cfg.actuators_live or cfg.system.profile == "field") and cfg.relay.heartbeat_timeout_s <= 0:
        raise ConfigError("relay.heartbeat_timeout_s must be > 0 on real actuators / field profile")
    if cfg.bridge.status_stale_s < 2 * cfg.telemetry.status_interval_s:
        raise ConfigError("bridge.status_stale_s must be >= 2x telemetry.status_interval_s")
    if cfg.human_safety.notify_min_confidence < cfg.vision.human_min_confidence:
        raise ConfigError("human_safety.notify_min_confidence must be >= vision.human_min_confidence")
    if cfg.aiming.human_hold_s < cfg.controller.target_lost_s:
        raise ConfigError("aiming.human_hold_s must be >= controller.target_lost_s")
    if cfg.controller.loop_stall_warn_s <= cfg.controller.loop_period_s:
        raise ConfigError("controller.loop_stall_warn_s must be > controller.loop_period_s")
    if cfg.relay.heartbeat_timeout_s and cfg.relay.heartbeat_timeout_s < 2 * cfg.controller.loop_period_s:
        raise ConfigError("relay.heartbeat_timeout_s must be at least 2x controller.loop_period_s")

    if cfg.system.profile == "field":
        unvalidated = (
            cfg.unvalidated_items() + cfg.unvalidated_policy_items() + cfg.unvalidated_aiming_items()
        )
        if unvalidated:
            raise ConfigError(
                "profile 'field' refused: unvalidated safety items: " + ", ".join(unvalidated)
            )
    if cfg.system.profile == "field":
        if not cfg.bridge.backend_url.startswith("https://"):
            raise ConfigError("profile 'field' requires bridge.backend_url to use https")
        if cfg.bridge.assume_clock_synced_if_unknown:
            raise ConfigError("profile 'field' refuses bridge.assume_clock_synced_if_unknown")


def parse_config(raw: dict[str, Any], source: str = "<memory>") -> BeeGuardConfig:
    """Build a validated config from a parsed TOML document (dict)."""
    raw = dict(raw)
    cfg = BeeGuardConfig(
        system=_parse_system(_table(raw, "system", "")),
        pir=_parse_pir(_table(raw, "pir", "")),
        relay=_parse_relay(_table(raw, "relay", "")),
        servo=_parse_servo(_table(raw, "servo", "")),
        controller=_parse_controller(_table(raw, "controller", "")),
        vision=_parse_vision(_table(raw, "vision", "")),
        deterrence=_parse_deterrence(_table(raw, "deterrence", "")),
        events=_parse_events(_table(raw, "events", "")),
        tracking=_parse_tracking(_table(raw, "tracking", "")),
        permissions=_parse_permissions(_table(raw, "permissions", "")),
        human_safety=_parse_human_safety(_table(raw, "human_safety", "")),
        bridge=_parse_bridge(_table(raw, "bridge", "")),
        media=_parse_media(_table(raw, "media", "")),
        persistence=_parse_persistence(_table(raw, "persistence", "")),
        telemetry=_parse_telemetry(_table(raw, "telemetry", "")),
        aiming=_parse_aiming(_table(raw, "aiming", "")),
        search=_parse_search(_table(raw, "search", "")),
        source=source,
    )
    _no_leftovers(raw, "<root>")
    _cross_check(cfg)
    return cfg


REMOVE_KEY = "_remove"


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``overlay`` into a copy of ``base`` (tables merge, values replace).

    An overlay table may contain ``_remove = ["key", ...]`` to delete keys
    inherited from earlier files at that level (e.g. a species).
    """
    out = copy.deepcopy(base)
    removals = overlay.get(REMOVE_KEY, [])
    if not isinstance(removals, list) or not all(isinstance(k, str) for k in removals):
        raise ConfigError(f"{REMOVE_KEY} must be a list of key names")
    for key in removals:
        out.pop(key, None)
    for key, value in overlay.items():
        if key == REMOVE_KEY:
            continue
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _read_toml(p: Path) -> dict[str, Any]:
    try:
        with p.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {p}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {p}: {exc}") from exc


def load_config(
    *paths: str | Path | None, overrides: dict[str, Any] | None = None
) -> BeeGuardConfig:
    """Load configs/default.toml, overlay each given file in order, then ``overrides``.

    Every file is an overlay on the safe defaults, so a local file only has
    to contain the values it changes.
    """
    files = [DEFAULT_CONFIG_PATH]
    for path in paths:
        if path is None:
            continue
        p = Path(path)
        if p.resolve() != DEFAULT_CONFIG_PATH:
            files.append(p)
    raw: dict[str, Any] = {}
    for f in files:
        raw = deep_merge(raw, _read_toml(f))
    if overrides:
        raw = deep_merge(raw, overrides)
    return parse_config(raw, source=" + ".join(str(f) for f in files))


def resolve_path(path: str) -> Path:
    """Resolve a config path relative to the project root."""
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p
