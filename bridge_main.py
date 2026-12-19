"""BeeGuard cloud bridge: separate process next to the safety controller (Stage 5B).

    python bridge_main.py --config configs/site.toml
    python bridge_main.py --config configs/sim_bridge.toml --duration 60

The bridge only READS what the controller writes (event log, status file) and
talks to the backend device API. It cannot switch outputs or move servos, and
the controller keeps protecting the hives if the bridge or the network fails.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path

from config import ConfigError, load_config, resolve_path

log = logging.getLogger("beeguard.bridge")


def build_bridge(cfg, *, transport=None):  # type: ignore[no-untyped-def]
    from bridge.client import DeviceApiClient, load_credentials
    from bridge.queue import OutboxQueue
    from bridge.runner import Bridge
    from bridge.source import EventLogReader
    from bridge.timebase import TimeBase
    from core.events import BOOT_ID, CachedClockSync

    b = cfg.bridge
    device_id, device_key = load_credentials(resolve_path(b.credentials_file))
    client = DeviceApiClient(b.backend_url, device_id, device_key, b.request_timeout_s, transport=transport)
    queue = OutboxQueue(resolve_path(b.queue_path), b.queue_max_ops, max_backoff_s=b.max_backoff_s)
    reader = EventLogReader(resolve_path(cfg.events.directory))
    timebase = TimeBase(BOOT_ID, synced=CachedClockSync(), assume_synced_if_unknown=b.assume_clock_synced_if_unknown)
    status_path = resolve_path(cfg.telemetry.status_file) if cfg.telemetry.status_file else Path("/nonexistent")
    bridge = Bridge(cfg, client, queue, reader, timebase, status_path)
    if b.upload_media or cfg.human_safety.share_images:
        from bridge.media_uploader import MediaUploader
        from media.store import MediaStore

        m = cfg.media
        media_dir = resolve_path(m.directory)
        store = MediaStore(media_dir, max_bytes=int(m.max_storage_mb * 2**20), min_free_bytes=0,
                           retention_s={"animal": m.retention_animal_days * 86400,
                                        "human": m.retention_human_days * 86400})
        media_client = DeviceApiClient(b.backend_url, device_id, device_key, b.request_timeout_s,
                                       transport=transport)  # own connection: a slow upload never blocks heartbeats
        bridge.media = MediaUploader(cfg, media_client, queue, timebase, media_dir, store=store)
    return bridge


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BeeGuard cloud bridge (backend device API)")
    parser.add_argument("--config", action="append", default=[], help="overlay TOML (repeatable)")
    parser.add_argument("--duration", type=float, default=None, help="stop after N seconds")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request lines are not needed in the log
    try:
        cfg = load_config(*args.config)
    except ConfigError as exc:
        log.error("config error: %s", exc)
        return 2
    if not cfg.bridge.enabled:
        log.error("bridge.enabled is false; nothing to do")
        return 2
    if not cfg.telemetry.status_file:
        log.error("telemetry.status_file is empty: the bridge needs the controller's status file")
        return 2
    try:
        bridge = build_bridge(cfg)
    except Exception as exc:  # credentials, queue file ...
        log.error("bridge start failed: %s", exc)
        return 1
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: bridge.request_stop())
    try:
        bridge.run(max_duration_s=args.duration)
    finally:
        bridge.client.close()
        if bridge.media is not None:
            bridge.media.client.close()
        bridge.queue.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
