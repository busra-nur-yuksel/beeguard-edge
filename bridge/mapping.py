"""Controller events / status -> BeeGuard backend device API operations (Stage 5A).

Pure logic, no I/O. The controller's JSONL events are the source of truth:

| Controller event      | Backend call                                   |
|-----------------------|------------------------------------------------|
| ``target_confirmed``  | ``POST /device-api/threats`` (externalEventId = episode_id, idempotent) |
| ``deterrence_started``| ``PATCH /device-api/threats/{episode_id}`` deterrenceApplied/Method |
| ``status`` (episode)  | ``PATCH`` lastSeenAt + confidence (throttled; backend expires after 300 s) |
| ``episode_ended``     | ``PATCH`` status=resolved, resolvedAt, truthful deterrenceResult |
| ``human_detected``    | ``POST /device-api/human-detections`` (no position, no image, no count) |
| ``human_cleared``     | ``PATCH /device-api/human-detections/{id}`` endedAt |

Everything else (PIR ``motion``, ``state``, ``deterrence_denied`` ...) is not
sent: PIR motion alone is never a threat, and only confirmed episodes are.

Times are not resolved here. Payload fields holding a time carry a marker
``{"$t": [boot_id, mono, wall, clock_synced]}`` that the runner resolves with
:class:`bridge.timebase.TimeBase` right before sending (see its rules).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from config import BeeGuardConfig

TIME_KEY = "$t"


@dataclass(frozen=True)
class Op:
    kind: str  # "threat" | "human"
    op: str  # "create" | "update"
    external_id: str
    payload: dict[str, Any]


def time_ref(event: dict[str, Any], mono: float | None = None) -> dict[str, Any]:
    """Marker for a time on the event's boot (``mono`` defaults to the event's own)."""
    from bridge.timebase import iso, parse_wall

    ev_mono = float(event.get("mono") or 0.0)
    m = ev_mono if mono is None else float(mono)
    wall = event.get("wall")
    if m != ev_mono:  # another moment of the same boot: shift the recorded wall time
        ts = parse_wall(wall)
        wall = None if ts is None else iso(ts - (ev_mono - m))
    return {TIME_KEY: [event.get("boot_id", ""), m, wall, event.get("clock_synced")]}


@dataclass
class _EpisodeState:
    last_update_mono: float = float("-inf")
    ended: bool = False


@dataclass
class EventMapper:
    cfg: BeeGuardConfig
    episodes: dict[str, _EpisodeState] = field(default_factory=dict)
    ignored: int = 0

    def __post_init__(self) -> None:
        m = self.cfg.vision.wildlife_model
        self._class_ids = {m.label_map.get(name, name): cid for cid, name in m.expected_classes.items()}

    def model_class_id(self, label: str) -> int | None:
        return self._class_ids.get(label)

    def map(self, event: dict[str, Any]) -> list[Op]:
        handler = getattr(self, "_on_" + str(event.get("type")), None)
        if handler is None:
            self.ignored += 1
            return []
        return handler(event)

    # ---- animal threats --------------------------------------------------------------

    def _on_target_confirmed(self, e: dict[str, Any]) -> list[Op]:
        eid = e.get("episode_id")
        if not eid:
            return []
        if eid in self.episodes:  # re-confirmed within the same wake: an update only
            return [self._update(eid, e, confidence=e.get("confidence"))]
        self.episodes[eid] = _EpisodeState(last_update_mono=float(e.get("mono") or 0.0))
        payload: dict[str, Any] = {
            "externalEventId": eid,
            "animalClass": e["label"],
            "confidence": e["confidence"],
            "detectedAt": time_ref(e),
            "lastSeenAt": time_ref(e),
        }
        cid = self.model_class_id(e["label"])
        if cid is not None:
            payload["modelClassId"] = cid
        return [Op("threat", "create", eid, payload)]

    def _on_deterrence_started(self, e: dict[str, Any]) -> list[Op]:
        eid = e.get("episode_id")
        if not eid:
            return []
        return [self._update(eid, e, deterrenceApplied=True, deterrenceMethod=e.get("method"),
                             deterrenceResult="applied")]

    def _on_status(self, e: dict[str, Any]) -> list[Op]:
        ep = e.get("episode")
        if not ep:
            return []
        eid = ep["episode_id"]
        state = self.episodes.get(eid)
        if state is None or state.ended:
            return []
        mono = float(e.get("mono") or 0.0)
        if mono - state.last_update_mono < self.cfg.bridge.update_interval_s:
            return []
        state.last_update_mono = mono
        return [Op("threat", "update", eid, {"lastSeenAt": time_ref(e, ep["last_seen_mono"]),
                                             "confidence": ep["confidence"]})]

    def _on_episode_ended(self, e: dict[str, Any]) -> list[Op]:
        eid = e.get("episode_id")
        if not eid:
            return []
        self.episodes.setdefault(eid, _EpisodeState()).ended = True
        payload: dict[str, Any] = {
            "status": "resolved",
            "resolvedAt": time_ref(e),
            "lastSeenAt": time_ref(e, e.get("last_seen_mono")),
            "confidence": e.get("confidence"),
            "deterrenceApplied": bool(e.get("deterrence_applied")),
            "deterrenceResult": e.get("deterrence_result") or "unknown",
        }
        if e.get("deterrence_method"):
            payload["deterrenceMethod"] = e["deterrence_method"]
        return [Op("threat", "update", eid, payload)]

    def _update(self, eid: str, e: dict[str, Any], **fields: Any) -> Op:
        payload = {"lastSeenAt": time_ref(e), **{k: v for k, v in fields.items() if v is not None}}
        return Op("threat", "update", eid, payload)

    # ---- humans (owner notification only) ------------------------------------------

    def _on_human_detected(self, e: dict[str, Any]) -> list[Op]:
        hid = e.get("human_episode_id")
        if not hid or not self.cfg.human_safety.notify:
            return []
        return [Op("human", "create", hid, {
            "externalEventId": hid,
            "detectedAt": time_ref(e),
            "confidence": e.get("confidence"),
            "duringDeterrence": bool(e.get("during_deterrence")),
        })]

    def _on_human_cleared(self, e: dict[str, Any]) -> list[Op]:
        hid = e.get("human_episode_id")
        if not hid or not self.cfg.human_safety.notify:
            return []
        return [Op("human", "update", hid, {"endedAt": time_ref(e)})]

    # ---- media (Stage 5E) -------------------------------------------------------------

    def _on_media_saved(self, e: dict[str, Any]) -> list[Op]:
        """Photo/video file -> a media upload op (file reference only, never the bytes).

        Transfer permissions are separate from collection: animal media needs
        ``bridge.upload_media``; human media needs ``human_safety.share_images``.
        """
        media_id, kind = e.get("media_id"), e.get("event_kind")
        if not media_id or kind not in ("animal", "human") or not e.get("event_id"):
            return []
        if kind == "animal" and not self.cfg.bridge.upload_media:
            return []
        if kind == "human" and not self.cfg.human_safety.share_images:
            return []
        # capture time on the media thread's monotonic clock (same boot as the event line)
        captured = time_ref(e, e.get("captured_mono")) if e.get("captured_mono") is not None else None
        return [Op("media", "upload", str(media_id), {
            "eventKind": kind,
            "eventRef": e["event_id"],
            "kind": e.get("media_kind"),
            "file": e.get("file"),
            "contentType": e.get("content_type"),
            "sizeBytes": e.get("bytes"),
            "sha256": e.get("sha256"),
            "width": e.get("width"),
            "height": e.get("height"),
            "durationS": e.get("duration_s"),
            "capturedAt": captured,
        })]


def resolve_times(payload: Any, resolver) -> tuple[Any, str]:  # type: ignore[no-untyped-def]
    """Replace time markers. Returns (payload, "ok" | "pending" | "unresolvable")."""
    from bridge.timebase import Stamp

    worst = "ok"

    def walk(value: Any) -> Any:
        nonlocal worst
        if isinstance(value, dict):
            if set(value) == {TIME_KEY}:
                boot, mono, wall, synced = value[TIME_KEY]
                status, iso = resolver(Stamp(boot, mono, wall, synced))
                if status != "ok":
                    worst = "unresolvable" if status == "unresolvable" or worst == "unresolvable" else "pending"
                return iso
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    out = walk(payload)
    return out, worst
