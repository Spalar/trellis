"""usage.json updates from several processes at once."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from src.trellis import usage

ROOT = Path(__file__).resolve().parent.parent


def test_concurrent_processes_lose_no_counts():
    code = (
        "from src.trellis import usage\n"
        "for _ in range(25): usage.record_call('t', 'p', True, 1.0)"
    )
    workers = [subprocess.Popen([sys.executable, "-c", code], cwd=ROOT) for _ in range(4)]
    while any(w.poll() is None for w in workers):
        usage.get_usage()  # readers must not break the writers' replace
    assert [w.returncode for w in workers] == [0] * 4
    doc = usage.get_usage()
    assert doc["total_calls"] == doc["calls_by_tool"]["t"] == 100
    assert len(doc["last_calls"]) == 50


def test_records_even_if_the_lock_is_stuck(monkeypatch):
    monkeypatch.setattr(usage, "_try_lock", lambda fh: False)
    monkeypatch.setattr(usage, "_LOCK_WAIT", 0.02)
    usage.record_call("t", "p", True, 1.0)
    assert usage.get_usage()["total_calls"] == 1
