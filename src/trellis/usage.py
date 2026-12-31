"""MCP tool-call telemetry persisted to the trellis data directory.

Records every FastMCP tool invocation (tool name, project id, outcome,
duration) to <TRELLIS_DATA_DIR>/usage.json. The file is the only state —
there is no in-memory cache, so reads always reflect the latest persisted
document and survive process restarts. All mutations are serialized through
a module-level lock plus an OS lock on usage.json.lock (the MCP, API and CLI
processes share the file) and written atomically (tmp file + os.replace), and
any I/O or parse failure degrades to empty defaults rather than raising.
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator

from src.trellis.utils import get_trellis_data_dir

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_MAX_LAST_CALLS = 50
_LOCK_WAIT = 1.0  # seconds to wait for another process, then record anyway

_lock = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _usage_path(data_dir=None) -> Path:
    base = Path(data_dir) if data_dir is not None else get_trellis_data_dir()
    return base / "usage.json"


def _defaults() -> Dict[str, Any]:
    return {
        "total_calls": 0,
        "calls_by_tool": {},
        "errors": {},
        "chars_by_tool": {},
        "first_call_at": None,
        "last_call_at": None,
        "last_calls": [],
    }


@contextmanager
def _locked(data_dir=None) -> Iterator[None]:
    """Hold the thread lock and the cross-process lock for a read-modify-write.

    The OS drops the lock if its holder dies, so it cannot go stale.
    """
    path = _usage_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock, open(path.with_name(f"{path.name}.lock"), "a+b") as fh:
        deadline = time.monotonic() + _LOCK_WAIT
        while not _try_lock(fh) and time.monotonic() < deadline:
            time.sleep(0.01)
        yield  # closing the file releases the lock


def _try_lock(fh) -> bool:
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _retry_shared(action: Callable[[], Any]) -> Any:
    """Run `action`, retrying while Windows reports the file open elsewhere."""
    for delay in (0.01, 0.02, 0.05, 0.1):
        try:
            return action()
        except PermissionError:
            time.sleep(delay)
    return action()


def _load(data_dir=None) -> Dict[str, Any]:
    """Load the usage doc; corrupt or missing file yields fresh defaults."""
    try:
        doc = json.loads(
            _retry_shared(lambda: _usage_path(data_dir).read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError):
        return _defaults()
    if not isinstance(doc, dict):
        return _defaults()
    doc = {**_defaults(), **doc}
    for key in ("calls_by_tool", "errors", "chars_by_tool"):
        if not isinstance(doc[key], dict):
            doc[key] = {}
    if not isinstance(doc["last_calls"], list):
        doc["last_calls"] = []
    if not isinstance(doc["total_calls"], int):
        doc["total_calls"] = 0
    return doc


def _persist(doc: Dict[str, Any], data_dir=None) -> None:
    """Write the usage doc atomically so readers never see a partial file."""
    path = _usage_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Per-process tmp name: the MCP, API and CLI processes share this file.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    _retry_shared(lambda: os.replace(tmp, path))


def record_call(
    tool: str, project_id: str, ok: bool, duration_ms: float, response_chars: int = 0
) -> None:
    """Record one tool call: bump counters, append the ring entry, persist.

    response_chars (the size of the answer sent to the agent) is summed per
    tool in chars_by_tool, so the costliest tools are easy to find.

    Never raises: telemetry failures must not break the tool call being
    recorded. On a corrupt/missing usage file the document is reset to
    defaults and the call recorded on top of that.
    """
    try:
        with _locked():
            doc = _load()
            entry = {
                "at": _now_iso(),
                "tool": str(tool),
                "project_id": str(project_id or ""),
                "ok": bool(ok),
                "duration_ms": float(duration_ms),
                "response_chars": int(response_chars),
            }
            tool = str(tool)
            doc["total_calls"] += 1
            doc["calls_by_tool"][tool] = doc["calls_by_tool"].get(tool, 0) + 1
            sizes = doc.setdefault("chars_by_tool", {})
            sizes[tool] = sizes.get(tool, 0) + int(response_chars)
            if not ok:
                doc["errors"][tool] = doc["errors"].get(tool, 0) + 1
            if doc["first_call_at"] is None:
                doc["first_call_at"] = entry["at"]
            doc["last_call_at"] = entry["at"]
            last_calls = doc["last_calls"]
            last_calls.append(entry)
            if len(last_calls) > _MAX_LAST_CALLS:
                del last_calls[: len(last_calls) - _MAX_LAST_CALLS]
            _persist(doc)
    except Exception:
        pass


def get_usage(data_dir=None) -> Dict[str, Any]:
    """Return the current usage doc with every key filled in."""
    return _load(data_dir)


def reset_usage(data_dir=None) -> Dict[str, Any]:
    """Reset telemetry to empty defaults and persist that (for tests)."""
    doc = _defaults()
    try:
        with _locked(data_dir):
            _persist(doc, data_dir)
    except Exception:
        pass
    return doc
