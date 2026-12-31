"""find_symbol ranking by use, and module names shadowed by locals."""

from __future__ import annotations

import sqlite3

import pytest

from src.trellis import graph_queries as gq
from src.trellis.python_call_indexer import PythonCallGraphIndexer
from src.trellis.utils import get_code_graph_path


@pytest.fixture
def index(tmp_path):
    """add(path, type, name, line) -> node id, and the open connection."""
    conn = sqlite3.connect(str(get_code_graph_path(tmp_path) / "index.db"))
    conn.executescript(
        """
        CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE nodes (id INTEGER PRIMARY KEY, file_id INTEGER, type TEXT, name TEXT,
            qualified_name TEXT, start_line INTEGER, end_line INTEGER);
        CREATE TABLE edges (id INTEGER PRIMARY KEY, source_id INTEGER, target_id INTEGER,
            relation TEXT, metadata TEXT, confidence TEXT NOT NULL DEFAULT 'extracted');
        """
    )

    def add(path, kind, name, line):
        conn.execute("INSERT OR IGNORE INTO files (path) VALUES (?)", (path,))
        return conn.execute(
            "INSERT INTO nodes (file_id, type, name, qualified_name, start_line, end_line)"
            " SELECT id, ?, ?, ?, ?, ? FROM files WHERE path = ?",
            (kind, name, name, line, line + 1, path),
        ).lastrowid

    yield add, conn
    conn.close()


def _edge(conn, source, target, relation="calls", confidence="extracted"):
    conn.execute(
        "INSERT INTO edges (source_id, target_id, relation, confidence) VALUES (?, ?, ?, ?)",
        (source, target, relation, confidence),
    )


def _ranked(conn, name="charge"):
    return [m["file_path"] for m in gq.find_symbol(conn, name)]


def test_most_used_definition_ranks_first(index):
    add, conn = index
    unused = add("a.py", "function", "charge", 1)
    used = add("pkg/deep/billing.py", "function", "charge", 1)
    in_test = add("tests/x.py", "function", "charge", 1)
    callers = [add("pkg/views.py", "function", f"v{i}", i) for i in range(4)]
    test_caller = add("tests/test_v.py", "function", "test_v", 1)
    assert _ranked(conn) == ["a.py", "pkg/deep/billing.py", "tests/x.py"]

    # Guesses and test callers do not count, and test definitions stay last.
    _edge(conn, callers[0], unused, confidence="ambiguous")
    _edge(conn, test_caller, unused)
    _edge(conn, callers[0], used)
    for caller in callers:
        _edge(conn, caller, in_test)
    assert _ranked(conn) == ["pkg/deep/billing.py", "a.py", "tests/x.py"]


def test_importers_count_as_use(index):
    add, conn = index
    add("a.py", "function", "charge", 1)
    used = add("pkg/billing.py", "function", "charge", 1)
    _edge(conn, add("pkg/views.py", "module", "<module>", 1), used, relation="imports")
    assert _ranked(conn)[0] == "pkg/billing.py"
    assert gq.caller_counts(conn, [used]) == {}


def test_locals_shadow_imported_modules(index, tmp_path):
    add, conn = index
    (tmp_path / "config.py").write_text("def load():\n    pass\n", encoding="utf-8")
    source = """import config
def by_param(config):
    config.load()
def by_local():
    config = object()
    config.load()
def by_closure(config):
    def inner():
        config.load()
def real():
    config.load()
def optional():
    try:
        import config
    except ImportError:
        config = None
    config.load()
"""
    (tmp_path / "main.py").write_text(source, encoding="utf-8")
    add("config.py", "function", "load", 1)
    for line, text in enumerate(source.splitlines(), start=1):
        if "def " in text:
            add("main.py", "function", text.split("def ")[1].split("(")[0], line)
    conn.commit()
    PythonCallGraphIndexer(str(tmp_path)).index_calls()
    callers = conn.execute(
        "SELECT s.name FROM edges e JOIN nodes s ON s.id = e.source_id ORDER BY s.name"
    )
    assert [name for (name,) in callers] == ["optional", "real"]
