"""NoteGraph: mention targets, frontmatter parsing and released connections."""

from __future__ import annotations

import sqlite3

import pytest

from src.trellis.knowledge_graph import NoteGraph
from src.trellis.utils import get_code_graph_path

NODES = [
    ("tests/test_a.py", "function", "charge", "Fake.charge", 1),
    ("a.py", "class", "UserService", "UserService", 1),
    ("a.py", "method", "get_user", "UserService.get_user", 2),
    ("b.py", "method", "charge", "Billing.charge", 5),
]


@pytest.fixture
def db_path(tmp_path):
    path = get_code_graph_path(tmp_path) / "index.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE nodes (id INTEGER PRIMARY KEY, file_id INTEGER, type TEXT, name TEXT,
            qualified_name TEXT, start_line INTEGER, end_line INTEGER);
        """
    )
    for rel, kind, name, qname, line in NODES:
        conn.execute("INSERT OR IGNORE INTO files (path) VALUES (?)", (rel,))
        conn.execute(
            "INSERT INTO nodes (file_id, type, name, qualified_name, start_line, end_line)"
            " SELECT id, ?, ?, ?, ?, ? FROM files WHERE path = ?",
            (kind, name, qname, line, line + 1, rel),
        )
    conn.commit()
    conn.close()
    return path


def _mentions(graph):
    data = graph.build_graph()
    ids = {n["id"] for n in data["nodes"]}
    assert all(e["source"] in ids and e["target"] in ids for e in data["edges"])
    targets = sorted(e["target"] for e in data["edges"] if e["type"] == "mentions")
    return targets, sorted(u["target"] for u in data["stats"]["unresolved_mentions"])


def test_mentions_target_emitted_nodes(tmp_path, db_path):
    graph = NoteGraph(str(tmp_path))
    graph.save_note("n", "See @get_user, @UserService and @gone_func.")
    assert _mentions(graph) == (["func:a.py:UserService.get_user"], ["UserService", "gone_func"])


def test_plain_word_mention_needs_an_indexed_symbol(tmp_path, db_path):
    graph = NoteGraph(str(tmp_path))
    note = graph.save_note("n", "Uses @charge. Ask @alice or bob@charge about @charge-team.")
    assert _mentions(graph) == (["func:b.py:Billing.charge"], [])
    assert note.mentions == []

    graph.save_note("n", "Mail bob@charge or bob@charge.example only.")
    assert _mentions(graph)[0] == []


def test_code_note_edges_target_emitted_nodes(tmp_path, db_path):
    graph = NoteGraph(str(tmp_path))
    for note_id in ("func-UserService", "func-UserService-get_user"):
        graph.save_note(note_id, "doc").is_code_note = True
    _mentions(graph)
    documents = [e["target"] for e in graph.build_graph()["edges"] if e["type"] == "documents"]
    assert documents == ["func:a.py:UserService.get_user"]


def test_title_and_body_with_dashes_survive_reload(tmp_path):
    body = "Intro\n\n---\n\nAfter the rule"
    NoteGraph(str(tmp_path)).save_note("n", body, title="A --- B", tags=["x---y"])
    note = NoteGraph(str(tmp_path)).get_note("n")
    assert (note.title, note.tags, note.content) == ("A --- B", ["x---y"], body)


def test_note_without_frontmatter_keeps_leading_rule(tmp_path):
    graph = NoteGraph(str(tmp_path))
    (graph.notes_dir / "raw.md").write_text("--- not frontmatter --- text", encoding="utf-8")
    assert NoteGraph(str(tmp_path)).get_note("raw").content == "--- not frontmatter --- text"


def test_failed_query_releases_the_database(tmp_path, db_path, monkeypatch):
    opened = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        opened.append(real_connect(*args, **kwargs))
        return opened[-1]

    conn = real_connect(str(db_path))
    conn.execute("DROP TABLE nodes")
    conn.commit()
    conn.close()
    monkeypatch.setattr("src.trellis.knowledge_graph.sqlite3.connect", connect)

    with pytest.raises(sqlite3.OperationalError):
        NoteGraph(str(tmp_path)).build_graph()
    assert len(opened) == 2
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):  # closed
            conn.execute("SELECT 1")
    db_path.unlink()
