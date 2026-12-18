from __future__ import annotations

import json
import queue

from core.events import JsonlRecorder, MemoryRecorder, MultiRecorder
from core.runtime import NullRecorder, make_recorder

from .helpers import sim_cfg


def test_memory_recorder(clock) -> None:  # type: ignore[no-untyped-def]
    rec = MemoryRecorder(clock)
    rec.record("motion", source="pir")
    assert rec.types() == ["motion"]
    assert rec.events[0].mono == clock.now
    assert rec.of_type("motion")[0].data == {"source": "pir"}


def test_jsonl_recorder_writes_lines(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path)
    rec.record("state", src="IDLE", dst="DETECTING", reason="motion")
    rec.record("detection", bbox=(0.1, 0.2, 0.3, 0.4), label="wild_boar")
    rec.close()
    files = list(tmp_path.glob("events-*.jsonl"))
    assert len(files) == 1
    lines = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert [l["type"] for l in lines] == ["state", "detection"]
    assert lines[0]["dst"] == "DETECTING" and "wall" in lines[0] and "mono" in lines[0]
    rec.record("after_close")  # ignored, no exception


def test_jsonl_recorder_drops_instead_of_blocking(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rec = JsonlRecorder(tmp_path, max_queue=10)
    # Stop the writer thread so the queue cannot drain (simulates a stalled SD card).
    rec._queue.put(None)  # noqa: SLF001
    rec._thread.join(timeout=2)  # noqa: SLF001
    rec._queue = queue.Queue(maxsize=10)  # noqa: SLF001
    for i in range(15):
        rec.record("tick", i=i)
    assert rec.dropped == 5


def test_multi_and_null_recorders(clock) -> None:  # type: ignore[no-untyped-def]
    a, b = MemoryRecorder(clock), MemoryRecorder(clock)
    multi = MultiRecorder(a, b, NullRecorder())
    multi.record("x")
    multi.close()
    assert a.types() == b.types() == ["x"]


def test_make_recorder_respects_config(tmp_path) -> None:  # type: ignore[no-untyped-def]
    assert isinstance(make_recorder(sim_cfg(events={"enabled": False})), NullRecorder)
    rec = make_recorder(sim_cfg(events={"directory": str(tmp_path)}))
    assert isinstance(rec, JsonlRecorder)
    rec.close()
