"""In-memory stand-in for the BeeGuard backend device API (httpx.MockTransport).

Mirrors the real backend's contract (E:\\beeguard\\backend\\app\\api\\v1\\device_api.py):
idempotent creates on externalEventId, THREAT_NOT_FOUND for unknown updates,
error envelope ``{"error": {"code", "message"}}``. ``mode`` injects failures.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

DEVICE_ID = "6f1c0000-0000-4000-8000-000000000001"
DEVICE_KEY = "test-device-key-never-logged-0123456789"


class FakeBackend:
    def __init__(self) -> None:
        self.threats: dict[str, dict[str, Any]] = {}
        self.humans: dict[str, dict[str, Any]] = {}
        self.heartbeats: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.mode: str = "ok"  # ok | down | 500 | 429 | 401 | 422 | unpaired
        self.creates = 0
        self.media: dict[str, dict[str, Any]] = {}
        self.uploads: list[str] = []
        self.failed_reports: list[str] = []
        self.media_mode: str = "ok"  # ok | drop (connection lost mid-upload) | reject (415)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _err(self, status: int, code: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": code.lower()}})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/device-api")
        self.calls.append((request.method, path))
        if self.mode == "down":
            raise httpx.ConnectError("backend unreachable", request=request)
        if request.headers.get("X-Device-Key") != DEVICE_KEY or self.mode == "401":
            return self._err(401, "DEVICE_UNAUTHORIZED")
        if self.mode == "500":
            return self._err(500, "INTERNAL_ERROR")
        if self.mode == "429":
            return self._err(429, "RATE_LIMITED")
        if path.endswith("/media") and path != "/media" and request.method == "POST":
            return self._media_upload(request, path)
        body = json.loads(request.content) if request.content else {}
        if path == "/media" and request.method == "POST":
            store = self.threats if body["eventKind"] == "animal" else self.humans
            if body["eventRef"] not in store:
                return self._err(404, "THREAT_NOT_FOUND" if body["eventKind"] == "animal" else "HUMAN_DETECTION_NOT_FOUND")
            created = body["mediaId"] not in self.media
            self.media.setdefault(body["mediaId"], {**body, "status": "pending"})
            return httpx.Response(200, json={"mediaId": body["mediaId"], "status": "pending", "created": created})
        if path.startswith("/media/") and request.method == "PATCH":
            mid = path.split("/")[-1]
            if mid in self.media and self.media[mid]["status"] == "pending":
                self.media[mid]["status"] = "failed"
                self.media[mid]["reason"] = body.get("reason")
            self.failed_reports.append(mid)
            return httpx.Response(200, json={"mediaId": mid, "status": "failed", "created": False})
        if path == "/heartbeat":
            self.heartbeats.append(body)
            return httpx.Response(200, json={"deviceId": DEVICE_ID, "paired": True,
                                             "serverTime": "2026-12-19T10:00:00Z", "heartbeatIntervalSeconds": 30})
        if self.mode == "unpaired":
            return self._err(409, "DEVICE_NOT_PAIRED")
        if self.mode == "422":
            return self._err(422, "VALIDATION_ERROR")
        for base, store, missing in (("/threats", self.threats, "THREAT_NOT_FOUND"),
                                     ("/human-detections", self.humans, "HUMAN_DETECTION_NOT_FOUND")):
            if path == base and request.method == "POST":
                eid = body["externalEventId"]
                created = eid not in store
                if created:
                    self.creates += 1
                    store[eid] = {**body, "status": "active", "updates": []}
                else:
                    store[eid]["updates"].append(body)
                return httpx.Response(201 if created else 200, json={"externalEventId": eid, "created": created})
            if path.startswith(base + "/") and request.method == "PATCH":
                eid = path[len(base) + 1:]
                if eid not in store:
                    return self._err(404, missing)
                rec = store[eid]
                rec["updates"].append(body)
                for k, v in body.items():
                    if k == "deterrenceApplied":
                        rec[k] = rec.get(k, False) or v
                    elif k == "status" and rec.get("status") == "resolved":
                        continue
                    else:
                        rec[k] = v
                return httpx.Response(200, json={"externalEventId": eid, "created": False})
        return self._err(404, "NOT_FOUND")

    # ---- media (Stage 5E) -------------------------------------------------------------------

    @staticmethod
    def _multipart(request: httpx.Request) -> tuple[dict[str, str], bytes]:
        boundary = request.headers["content-type"].split("boundary=")[1].encode()
        fields: dict[str, str] = {}
        data = b""
        for part in request.content.split(b"--" + boundary):
            if b"\r\n\r\n" not in part:
                continue
            head, body = part.split(b"\r\n\r\n", 1)
            body = body[:-2] if body.endswith(b"\r\n") else body
            name = head.split(b'name="')[1].split(b'"')[0].decode()
            if name == "file":
                data = body
            else:
                fields[name] = body.decode()
        return fields, data

    def _media_upload(self, request: httpx.Request, path: str) -> httpx.Response:
        import hashlib

        if self.media_mode == "drop":
            raise httpx.ReadError("connection lost during upload", request=request)
        if self.media_mode == "reject":
            return self._err(415, "INVALID_MEDIA")
        base, ref = path.rsplit("/", 2)[0], path.rsplit("/", 2)[1]
        store = self.threats if base == "/threats" else self.humans
        if ref not in store:
            return self._err(404, "THREAT_NOT_FOUND" if base == "/threats" else "HUMAN_DETECTION_NOT_FOUND")
        fields, data = self._multipart(request)
        if hashlib.sha256(data).hexdigest() != fields.get("sha256"):
            return self._err(422, "MEDIA_INTEGRITY_FAILED")
        mid = fields["mediaId"]
        item = self.media.get(mid)
        if item is not None and item.get("status") == "ready":
            return httpx.Response(200, json={"mediaId": mid, "status": "ready", "created": False})
        self.media[mid] = {**(item or {}), "status": "ready", "data": data, "event": ref, **fields}
        self.uploads.append(mid)
        return httpx.Response(200, json={"mediaId": mid, "status": "ready", "created": item is None})
