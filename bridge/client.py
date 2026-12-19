"""HTTP client for the BeeGuard backend device API (device credentials only).

Adapted from the platform's edge agent (``E:\\beeguard\\edge\\beeguard_agent\\
api_client.py``). The device key is sent only in the ``X-Device-Key`` header and
never appears in exceptions, logs or telemetry.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

USER_AGENT = "beeguard-bridge/1.0"


class ApiError(Exception):
    def __init__(self, status: int, code: str | None, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code

    @property
    def retryable(self) -> bool:
        """Retry later instead of dropping: server/network trouble, rate limit, auth, pairing."""
        if self.status >= 500 or self.status in (408, 429):
            return True
        return self.code in ("DEVICE_UNAUTHORIZED", "DEVICE_NOT_PAIRED", "THREAT_NOT_FOUND",
                             "HUMAN_DETECTION_NOT_FOUND")


class CredentialsError(Exception):
    pass


def load_credentials(path: str | Path) -> tuple[str, str]:
    """``{"deviceId": ..., "deviceKey": ...}``; the error never contains the key."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        device_id, device_key = str(data["deviceId"]), str(data["deviceKey"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CredentialsError(f"device credentials unreadable: {p} ({type(exc).__name__})") from None
    if not device_id or not device_key:
        raise CredentialsError(f"device credentials incomplete: {p}")
    return device_id, device_key


class DeviceApiClient:
    def __init__(self, base_url: str, device_id: str, device_key: str, timeout: float = 10.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not device_id or not device_key:
            raise CredentialsError("device id and key are required")
        self.device_id = device_id
        self._client = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1/device-api",
            timeout=timeout,
            transport=transport,
            headers={"X-Device-Id": device_id, "X-Device-Key": device_key, "User-Agent": USER_AGENT},
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        resp = self._client.request(method, path, **kwargs)
        if resp.status_code >= 400:
            try:
                err = resp.json().get("error", {})
            except ValueError:
                err = {}
            raise ApiError(resp.status_code, err.get("code"), str(err.get("message", ""))[:200])
        return dict(resp.json())

    # ---- endpoints ---------------------------------------------------------------------

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/heartbeat", json={"deviceId": self.device_id, **payload})

    def config(self) -> dict[str, Any]:
        return self._request("GET", "/config")

    def send(self, kind: str, op: str, external_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        base = {"threat": "/threats", "human": "/human-detections"}[kind]
        if op == "create":
            return self._request("POST", base, json={"deviceId": self.device_id, **payload})
        return self._request("PATCH", f"{base}/{external_id}", json=payload)

    def upload_media(self, kind: str, external_id: str, data: bytes, content_type: str) -> dict[str, Any]:
        base = {"threat": "/threats", "human": "/human-detections"}[kind]
        ext = {"image/jpeg": "jpg", "image/png": "png"}[content_type]
        return self._request("POST", f"{base}/{external_id}/media",
                             files={"file": (f"snapshot.{ext}", data, content_type)})

    def close(self) -> None:
        self._client.close()
