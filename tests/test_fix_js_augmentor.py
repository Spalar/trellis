"""JSGraphAugmentor: which class and method a JS call site is linked to."""

from __future__ import annotations

import re
import sqlite3

import pytest

from src.trellis.js_graph_augmentor import OWNED_META, JSGraphAugmentor

SCHEMA = """
CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE);
CREATE TABLE nodes (id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, type TEXT NOT NULL,
    name TEXT NOT NULL, qualified_name TEXT, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL);
CREATE TABLE edges (id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
    relation TEXT NOT NULL, metadata TEXT, confidence TEXT NOT NULL DEFAULT 'extracted');
CREATE UNIQUE INDEX idx_edges_unique
    ON edges(source_id, target_id, relation, COALESCE(metadata, ''));
"""


class Project:
    """A temp project whose index.db is built from simply formatted sources.

    A line starting with `class X` opens a class closed by a line `}`; members
    are one-liners indented by two spaces.
    """

    def __init__(self, root):
        self.root = root
        self.db = root / "index.db"
        self.ids = {}
        conn = sqlite3.connect(str(self.db))
        conn.executescript(SCHEMA)
        conn.close()

    def _execute(self, sql, params=()):
        conn = sqlite3.connect(str(self.db))
        try:
            rowid = conn.execute(sql, params).lastrowid
            conn.commit()
            return rowid
        finally:
            conn.close()

    def _node(self, path, file_id, kind, name, qualified, start, end):
        self.ids[f"{path}:{qualified}"] = self._execute(
            "INSERT INTO nodes (file_id, type, name, qualified_name, start_line, end_line)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (file_id, kind, name, qualified, start, end),
        )

    def add(self, path, source):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
        lines = source.splitlines()
        file_id = self._execute("INSERT INTO files (path) VALUES (?)", (path,))
        self._node(path, file_id, "module", "<module>", "<module>", 1, len(lines))
        cls = None
        for number, line in enumerate(lines, 1):
            if m := re.match(r"(?:export (?:default )?)?class (\w+)", line):
                cls = m.group(1)
                end = number if line.endswith("}") else lines.index("}", number) + 1
                self._node(path, file_id, "class", cls, cls, number, end)
            elif line == "}":
                cls = None
            elif m := re.match(r"(?:  |function )(\w+)\(.*\{", line):
                name = m.group(1)
                qualified = f"{cls}.{name}" if cls else f"{name}@{number}"
                self._node(path, file_id, "method", name, qualified, number, number)

    def relate(self, source, target, relation):
        self._execute(
            "INSERT INTO edges (source_id, target_id, relation) VALUES (?, ?, ?)",
            (self.ids[source], self.ids[target], relation),
        )

    def augment(self):
        """(returned counts, {(source, target)} of the edges written)."""
        result = JSGraphAugmentor(str(self.root), str(self.db)).augment()
        names = {node_id: name for name, node_id in self.ids.items()}
        conn = sqlite3.connect(str(self.db))
        try:
            rows = conn.execute(
                "SELECT source_id, target_id FROM edges WHERE metadata = ?", (OWNED_META,)
            ).fetchall()
        finally:
            conn.close()
        return result, {(names[s], names[t]) for s, t in rows}


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)


SHAPES = """\
class Circle {
  constructor() {}
  draw() {}
}
class Square {
  constructor() {}
  draw() { this.fill(); }
  fill() {}
}
"""


def test_methods_resolve_within_their_own_class(project):
    project.add("shapes.js", SHAPES)
    project.add(
        "main.js",
        "class App {\n"
        "  constructor() { this._sq = new Square(); }\n"
        "  run() { this._sq.draw(); }\n"
        "}\n",
    )
    _, edges = project.augment()
    assert edges == {
        ("main.js:App.constructor", "shapes.js:Square"),
        ("main.js:App.constructor", "shapes.js:Square.constructor"),
        ("main.js:App.run", "shapes.js:Square.draw"),
        ("shapes.js:Square.draw", "shapes.js:Square.fill"),
    }


def test_class_without_the_method_does_not_borrow_a_neighbours(project):
    project.add("a.js", "class Has {\n  constructor() {}\n  go() {}\n}\nclass Lacks {\n  run() { this.go(); }\n}\n")
    project.add("b.js", "function main() { new Lacks(); }\n")
    _, edges = project.augment()
    assert edges == {("b.js:main@1", "a.js:Lacks")}


def test_method_inherited_in_the_same_file(project):
    project.add(
        "a.js",
        "class Base {\n  constructor() {}\n  go() {}\n}\nclass Sub extends Base {\n  run() { this.go(); }\n}\n",
    )
    project.relate("a.js:Sub", "a.js:Base", "inherits")
    project.add("b.js", "function main() { new Sub(); }\n")
    _, edges = project.augment()
    assert edges == {
        ("a.js:Sub.run", "a.js:Base.go"),
        ("b.js:main@1", "a.js:Sub"),
        ("b.js:main@1", "a.js:Base.constructor"),
    }


def test_commands_registered_in_one_file_keep_their_own_execute(project):
    project.add(
        "commands.js",
        "commandFactory.register({\n  name: 'first',\n  execute() {},\n});\n"
        "commandFactory.register({\n  name: 'second',\n  execute() {},\n});\n",
    )
    project.add("main.js", "function go(editor) { editor.execute('second'); }\n")
    _, edges = project.augment()
    assert edges == {("main.js:go@1", "commands.js:execute@7")}


@pytest.mark.parametrize("class_name", ["map", "Map"])
def test_builtin_constructor_is_not_bound_to_a_project_class(project, class_name):
    project.add("lib/geo.js", f"class {class_name} {{\n  constructor() {{}}\n}}\n")
    project.add("main.js", "function run() { return new Map(); }\n")
    project.relate("main.js:<module>", f"lib/geo.js:{class_name}", "imports")
    assert project.augment()[1] == set()


def test_builtin_name_is_bound_when_imported(project):
    project.add("lib/geo.js", "export class Map {\n}\n")
    project.add("main.js", "import { Map } from './lib/geo';\nfunction run() { return new Map(); }\n")
    assert project.augment()[1] == {("main.js:run@2", "lib/geo.js:Map")}


@pytest.mark.parametrize(
    "header",
    ["import { Client } from 'pg';", "const { Client } = require('pg');", "import Client from 'pg';"],
)
def test_package_import_is_not_bound_to_a_project_class(project, header):
    project.add("src/client.js", "class Client {\n}\n")
    project.add("main.js", f"{header}\nfunction run() {{ return new Client(); }}\n")
    assert project.augment()[1] == set()


@pytest.mark.parametrize(
    "header",
    ["import UI from './ui';", "import { Ui as UI } from './ui';", "const UI = require('./ui');"],
)
def test_imported_class_is_bound_under_its_local_name(project, header):
    project.add("ui.js", "export default class Ui {\n}\n")
    project.add("main.js", f"{header}\nfunction run() {{ return new UI(); }}\n")
    assert project.augment()[1] == {("main.js:run@2", "ui.js:Ui")}


def test_unimported_name_needs_a_single_js_candidate(project):
    project.add("main.js", "function run() { new Unique(); new Twice(); new Pythonic(); new Mock(); }\n")
    project.add("a.js", "class Unique {\n}\nclass Twice {\n}\n")
    project.add("b.js", "class Twice {\n}\n")
    project.add("c.py", "class Pythonic {\n}\n")
    project.add("tests/m.js", "class Mock {\n}\n")
    assert project.augment()[1] == {("main.js:run@1", "a.js:Unique")}


def test_component_key_resolves_through_the_registry_file(project):
    project.add("component/icon.js", "export default class Icon {\n}\n")
    project.add("ui/icon.js", "export default class Icon {\n}\n")
    project.add("graphics.js", "import Icon from './component/icon';\nclass Graphics {\n  getComponent(name) {}\n}\n")
    project.add("add.js", "function run(graphics) { graphics.getComponent('ICON'); }\n")
    assert project.augment()[1] == {("add.js:run@1", "component/icon.js:Icon")}


def test_counts_are_edges_added(project):
    project.add("shapes.js", "class Square {\n  constructor() {}\n}\n")
    project.add("main.js", "function run() { new Square(); new Square(); new Square(); }\n")
    result, edges = project.augment()
    assert result == {
        "command_calls": 0,
        "instantiation_uses": 2,
        "component_uses": 0,
        "property_calls": 0,
        "this_method_calls": 0,
        "legacy_removed": 0,
    }
    assert len(edges) == 2
    assert project.augment() == (result, edges)  # a re-run replaces them


def test_deeply_nested_file_does_not_stop_augmentation(project):
    project.add("deep.js", "var s = " + "+".join(["'x'"] * 3000) + ";\n")
    project.add("shapes.js", "class Square {\n}\n")
    project.add("main.js", "// é\nfunction run() { new Square(); }\n")
    assert project.augment()[1] == {("main.js:run@2", "shapes.js:Square")}
