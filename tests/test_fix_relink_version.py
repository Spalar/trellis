"""An edge-logic upgrade re-links existing indexes once, per kind that succeeds."""

from __future__ import annotations

import json
import sqlite3

import pytest

from src.trellis.bridge import CodeGraphBridge
from src.trellis.js_graph_augmentor import OWNED_META
from src.trellis.utils import get_code_graph_path

VERSION = CodeGraphBridge.EDGE_LOGIC_VERSION
FILES = {
    "mod.py": "def helper():\n    pass\n\n\ndef run():\n    helper()\n",
    "app.js": "function start() {\n  return 1;\n}\n",
}
NODES = [
    (1, "mod.py", "helper", 1, 2),
    (2, "mod.py", "run", 5, 6),
    (3, "app.js", "start", 1, 3),
]


@pytest.fixture
def project(tmp_path):
    """A repo and index whose .py and .js files are linked and unchanged."""
    db_path = get_code_graph_path(tmp_path) / "index.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT, indexed_at INTEGER);
        CREATE TABLE nodes (id INTEGER PRIMARY KEY, file_id INTEGER, type TEXT, name TEXT,
            qualified_name TEXT, start_line INTEGER, end_line INTEGER);
        CREATE TABLE edges (id INTEGER PRIMARY KEY, source_id INTEGER, target_id INTEGER,
            relation TEXT, metadata TEXT);
        """
    )
    for file_id, (path, text) in enumerate(FILES.items(), 1):
        (tmp_path / path).write_text(text, encoding="utf-8")
        conn.execute("INSERT INTO files VALUES (?, ?, 100)", (file_id, path))
    for node_id, path, name, start, end in NODES:
        conn.execute(
            "INSERT INTO nodes SELECT ?, id, 'function', ?, ?, ?, ? FROM files WHERE path = ?",
            (node_id, name, name, start, end, path),
        )
    conn.commit()
    conn.close()
    return tmp_path, db_path


def _state_file(db_path):
    return db_path.parent / CodeGraphBridge.EDGE_STATE_FILE


def _state(db_path):
    return json.loads(_state_file(db_path).read_text(encoding="utf-8"))


def _write_state(root, db_path, **extra):
    """State an already linked index holds; `extra` adds e.g. the version."""
    digests = CodeGraphBridge(str(root))._index_snapshot(db_path)
    _state_file(db_path).write_text(json.dumps({**digests, **extra}), encoding="utf-8")
    return digests


def _bridge(root, monkeypatch, fail):
    """Bridge whose re-links are recorded; kinds in the (mutable) `fail` set fail."""
    bridge = CodeGraphBridge(str(root))
    calls: list = []

    def heal(python=True, js=True):
        calls.append((python, js))
        return {k for k, asked in (("py", python), ("js", js)) if asked and k in fail}

    monkeypatch.setattr(bridge, "_heal_custom_edges", heal)
    return bridge, calls


@pytest.mark.parametrize("extra", [{}, {"version": VERSION - 1}, {"mod.py": 100}])
def test_state_of_older_logic_relinks_both_kinds_once(project, monkeypatch, extra):
    root, db_path = project
    digests = _write_state(root, db_path, **extra)
    bridge, calls = _bridge(root, monkeypatch, set())
    for _ in range(3):
        bridge._ensure_call_edges()
    assert calls == [(True, True)]
    assert _state(db_path) == {"version": VERSION, **digests}

    restarted, calls = _bridge(root, monkeypatch, set())
    restarted._ensure_call_edges()
    assert calls == []


def test_current_state_does_not_relink(project, monkeypatch):
    root, db_path = project
    _write_state(root, db_path, version=VERSION)
    bridge, calls = _bridge(root, monkeypatch, set())
    bridge._ensure_call_edges()
    assert calls == []


def test_failed_kind_is_not_recorded_until_its_retry_succeeds(project, monkeypatch):
    root, db_path = project
    digests = _write_state(root, db_path)
    fail = {"js"}
    bridge, calls = _bridge(root, monkeypatch, fail)
    bridge._ensure_call_edges()
    bridge._ensure_call_edges()  # backing off
    assert calls == [(True, True)]
    assert _state(db_path) == {"version": VERSION, "py": digests["py"]}

    fail.clear()
    bridge._retry_at = 0  # back-off elapsed
    bridge._ensure_call_edges()
    bridge._ensure_call_edges()
    assert calls == [(True, True), (False, True)]
    assert _state(db_path) == {"version": VERSION, **digests}


def test_failed_kind_is_retried_after_a_restart(project, monkeypatch):
    root, db_path = project
    _write_state(root, db_path)
    first, _ = _bridge(root, monkeypatch, {"js"})
    first._ensure_call_edges()

    second, calls = _bridge(root, monkeypatch, set())
    second._ensure_call_edges()
    second._ensure_call_edges()
    assert calls == [(False, True)]


def test_python_change_while_js_backs_off_keeps_js_unrecorded(project, monkeypatch):
    root, db_path = project
    _write_state(root, db_path)
    bridge, calls = _bridge(root, monkeypatch, {"js"})
    bridge._ensure_call_edges()
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE files SET indexed_at = 200 WHERE path = 'mod.py'")
    conn.commit()
    conn.close()
    bridge._ensure_call_edges()
    assert calls == [(True, True), (True, False)]
    assert set(_state(db_path)) == {"version", "py"}


def test_failed_indexer_in_a_sync_is_retried(project, monkeypatch):
    root, db_path = project

    def boom(self):
        raise RuntimeError("no parser")

    bridge = CodeGraphBridge(str(root))
    with monkeypatch.context() as patch:
        patch.setattr("src.trellis.js_graph_augmentor.JSGraphAugmentor.augment", boom)
        result: dict = {}
        bridge._apply_custom_edges(result)
    assert "js_augmentor_error" in result and "call_indexer_error" not in result
    assert set(_state(db_path)) == {"version", "py"}

    bridge._retry_at = 0
    bridge._ensure_call_edges()
    assert set(_state(db_path)) == {"version", "py", "js"}


def test_upgrade_removes_stale_trellis_edges(project):
    """The real indexers drop wrong edges they wrote before, and only those."""
    root, db_path = project
    conn = sqlite3.connect(str(db_path))
    conn.executemany(
        "INSERT INTO edges (source_id, target_id, relation, metadata) VALUES (?, ?, 'calls', ?)",
        [
            (1, 2, '{"caller": "helper"}'),  # helper() does not call run()
            (3, 1, OWNED_META),  # start() calls nothing
            (3, 2, None),  # upstream's
        ],
    )
    conn.commit()
    conn.close()
    _write_state(root, db_path)

    CodeGraphBridge(str(root))._ensure_call_edges()

    conn = sqlite3.connect(str(db_path))
    edges = conn.execute("SELECT source_id, target_id FROM edges ORDER BY 1, 2").fetchall()
    conn.close()
    assert edges == [(2, 1), (3, 2)]
