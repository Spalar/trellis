"""Graph node ids: one per definition, and every edge joins two emitted nodes."""

from __future__ import annotations

import sqlite3
from collections import Counter
from pathlib import Path

import pytest

from src.trellis.bridge import CodeGraphBridge
from src.trellis.knowledge_graph import Note, NoteGraph, code_node_id
from src.trellis.utils import get_code_graph_path

NODES = [
    ("main.py", "function", "main", "main", 1),
    ("pkg/billing.py", "function", "charge", "charge", 1),
    ("pkg/billing.py", "method", "total", "Invoice.total", 9),
    ("pkg/billing.py", "method", "total", "Invoice.total", 5),  # getter/setter pair
    ("pkg/billing.py", "method", "total", "Refund.total", 20),
    ("pkg/legacy/billing.py", "function", "charge", "charge", 3),
    ("tests/test_app.py", "function", "charge", "charge", 1),
    ("tools/cli.py", "function", "main", "main", 7),
    ("web/app.js", "function", "render", None, 2),
]
MODULES = [{"path": "<root>"}, {"path": "pkg"}, {"path": "tools"}, {"path": "web"}]


@pytest.fixture
def project(tmp_path):
    conn = sqlite3.connect(str(get_code_graph_path(tmp_path) / "index.db"))
    conn.executescript(
        """
        CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE nodes (id INTEGER PRIMARY KEY, file_id INTEGER, type TEXT, name TEXT,
            qualified_name TEXT, start_line INTEGER, end_line INTEGER, signature TEXT);
        """
    )
    for path, kind, name, qname, line in NODES:
        conn.execute("INSERT OR IGNORE INTO files (path) VALUES (?)", (path,))
        conn.execute(
            "INSERT INTO nodes (file_id, type, name, qualified_name, start_line, end_line)"
            " SELECT id, ?, ?, ?, ?, ? FROM files WHERE path = ?",
            (kind, name, qname, line, line + 1, path),
        )
    conn.commit()
    conn.close()
    return tmp_path


def _bridge(project, monkeypatch, modules=MODULES, deps=()):
    bridge = CodeGraphBridge(str(project))
    pmap = {"modules": modules, "module_dependencies": list(deps)}
    monkeypatch.setattr(bridge, "project_map", lambda: pmap)
    return bridge


def _checked(graph):
    """Node ids -> node, after asserting the ids are unique and no edge dangles."""
    counts = Counter(n["id"] for n in graph["nodes"])
    assert max(counts.values()) == 1, counts.most_common(3)
    edges = graph.get("links", graph.get("edges"))
    assert [e for e in edges if e["source"] not in counts or e["target"] not in counts] == []
    return {n["id"]: n for n in graph["nodes"]}


def _mention_targets(project, content):
    graph = NoteGraph(str(project))
    graph.save_note("n", content)
    data = graph.build_graph()
    _checked(data)
    unresolved = [u["target"] for u in data["stats"]["unresolved_mentions"]]
    return sorted(e["target"] for e in data["edges"] if e["type"] == "mentions"), unresolved


def test_full_graph_keeps_same_named_functions_apart(project, monkeypatch):
    graph = _bridge(project, monkeypatch).get_graph_for_visualizer()
    nodes = _checked(graph)
    assert graph["view_mode"] == "full"
    assert {i for i in nodes if i.endswith((":main", ":charge"))} == {
        "func:main.py:main",
        "func:tools/cli.py:main",
        "func:pkg/billing.py:charge",
        "func:pkg/legacy/billing.py:charge",
        "func:tests/test_app.py:charge",
    }
    total = nodes["func:pkg/billing.py:Invoice.total"]
    assert (total["name"], total["qualified_name"], total["line"]) == ("total", "Invoice.total", 5)
    assert nodes["func:web/app.js:render"]["qualified_name"] == "render"
    links = {(e["source"], e["target"]) for e in graph["links"]}
    assert ("func:tools/cli.py:main", "mod:tools") in links
    assert ("func:main.py:main", "mod:<root>") in links


def test_simplified_graph_ids(project, monkeypatch):
    deps = [{"from": "tools", "to": "pkg"}, {"from": "tools", "to": "gone"}]
    graph = _bridge(project, monkeypatch, deps=deps).get_graph_for_visualizer(max_nodes=1)
    nodes = _checked(graph)
    assert graph["view_mode"] == "simplified"
    assert {"func:main.py:main", "func:tools/cli.py:main"} <= set(nodes)
    assert nodes["func:tools/cli.py:main"]["line"] == 7
    assert [e for e in graph["links"] if e["type"] == "depends_on"] == [
        {"source": "mod:tools", "target": "mod:pkg", "type": "depends_on"}
    ]


def test_links_to_an_unlisted_module_are_dropped(project, monkeypatch):
    bridge = _bridge(project, monkeypatch, modules=[{"path": "pkg"}])
    for max_nodes in (1, 2000):
        graph = bridge.get_graph_for_visualizer(max_nodes=max_nodes)
        _checked(graph)
        assert {e["target"] for e in graph["links"]} == {"mod:pkg"}


def test_knowledge_graph_and_code_graph_share_ids(project, monkeypatch):
    code = _checked(_bridge(project, monkeypatch).get_graph_for_visualizer())
    notes = _checked(NoteGraph(str(project)).build_graph())
    functions = {i for i in code if i.startswith("func:")}
    assert functions == set(notes)
    for node_id in functions:
        node = notes[node_id]
        assert node_id == code_node_id(node["file_path"], node["qualified_name"])
        assert node["line"] == code[node_id]["line"]


def test_shared_name_mention_links_to_the_best_definition(project):
    # Non-test first, then by file; the exact qualified name beats a bare name.
    assert _mention_targets(project, "See @charge and @Refund.total.") == (
        ["func:pkg/billing.py:Refund.total", "func:pkg/billing.py:charge"],
        [],
    )


@pytest.mark.parametrize(
    "mention, target",
    [
        ("pkg/legacy/billing.py:charge", "func:pkg/legacy/billing.py:charge"),
        ("legacy/billing.py:charge", "func:pkg/legacy/billing.py:charge"),
        ("tests/test_app.py:charge", "func:tests/test_app.py:charge"),
        ("pkg/billing.py:Refund.total", "func:pkg/billing.py:Refund.total"),
        ("cli.py:main", "func:tools/cli.py:main"),
        ("main.py:main", "func:main.py:main"),
        ("Refund.total:see", "func:pkg/billing.py:Refund.total"),  # just punctuation
    ],
)
def test_pinned_mention_links_to_that_definition(project, mention, target):
    assert _mention_targets(project, f"Uses @{mention}.") == ([target], [])


def test_pinned_mention_of_a_missing_symbol_is_unresolved(project):
    assert _mention_targets(project, "@main.py:charge") == ([], ["main.py:charge"])


def test_pinned_mention_is_one_mention():
    note = Note("n", "n", "See @my_pkg/app.py:Svc.run, then @load_data and @lib/util.py", "n.md")
    assert sorted(note.mentions) == ["lib/util.py", "load_data", "my_pkg/app.py:Svc.run"]


def test_visualizer_builds_no_name_only_ids():
    html = (Path(__file__).parent.parent / "visualizer.html").read_text(encoding="utf-8")
    assert "`func:${func.file_path}:${name}`" in html
    assert "selectNodeById('func:'" not in html
