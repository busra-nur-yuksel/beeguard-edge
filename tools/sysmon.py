"""System resource sampling for benchmarks (CPU, RAM, temperature, throttling).

Uses psutil when available; on the Raspberry Pi it also reads the SoC
temperature from sysfs and the throttling flags from ``vcgencmd``. Every
metric is optional: a missing source is reported as ``None``, never guessed.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import psutil
except ImportError:  # pragma: no cover - depends on the environment
    psutil = None

THERMAL_ZONE = Path("/sys/class/thermal/thermal_zone0/temp")


def cpu_temperature_c() -> float | None:
    try:
        return int(THERMAL_ZONE.read_text().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def throttled_flags() -> str | None:
    """Raspberry Pi `vcgencmd get_throttled` (e.g. 'throttled=0x0'); None elsewhere."""
    exe = shutil.which("vcgencmd")
    if exe is None:
        return None
    try:
        out = subprocess.run([exe, "get_throttled"], capture_output=True, text=True, timeout=2)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def platform_info() -> dict[str, Any]:
    info: dict[str, Any] = {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
    }
    model = Path("/proc/device-tree/model")
    if model.exists():
        info["board"] = model.read_text(errors="ignore").strip("\x00\n ")
    if psutil is not None:
        info["ram_total_mb"] = round(psutil.virtual_memory().total / 2**20)
    return info


@dataclass
class Sample:
    t: float
    process_cpu_pct: float | None
    system_cpu_pct: float | None
    rss_mb: float | None
    temp_c: float | None


@dataclass
class SystemSampler:
    """Background sampler; use as a context manager around the measured work."""

    interval_s: float = 0.5
    samples: list[Sample] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc = psutil.Process() if psutil is not None else None

    def __enter__(self) -> SystemSampler:
        if self._proc is not None:
            self._proc.cpu_percent(None)  # prime the counters
            psutil.cpu_percent(None)
        self._thread = threading.Thread(target=self._run, name="sysmon", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._take()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._take()

    def _take(self) -> None:
        proc_cpu = sys_cpu = rss = None
        if self._proc is not None:
            proc_cpu = self._proc.cpu_percent(None)
            sys_cpu = psutil.cpu_percent(None)
            rss = self._proc.memory_info().rss / 2**20
        self.samples.append(Sample(time.monotonic(), proc_cpu, sys_cpu, rss, cpu_temperature_c()))

    def summary(self) -> dict[str, Any]:
        def stats(values: list[float | None]) -> dict[str, float] | None:
            vals = [v for v in values if v is not None]
            if not vals:
                return None
            return {"mean": round(sum(vals) / len(vals), 1), "max": round(max(vals), 1)}

        return {
            "samples": len(self.samples),
            "process_cpu_pct": stats([s.process_cpu_pct for s in self.samples]),
            "system_cpu_pct": stats([s.system_cpu_pct for s in self.samples]),
            "rss_mb": stats([s.rss_mb for s in self.samples]),
            "temp_c": stats([s.temp_c for s in self.samples]),
            "note": None if psutil is not None else "psutil not installed: CPU/RAM not measured",
        }
