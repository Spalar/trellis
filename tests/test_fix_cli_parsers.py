"""CLI parsers: file extensions and paths with spaces."""

from __future__ import annotations

from src.trellis.cli_parsers import parse_ast_search, parse_deps, parse_overview


def test_overview_keeps_whole_file_names():
    paths = [
        "src/user.component.ts",
        "src/user.controller.ts",
        "src/App.tsx",
        "web/data.json",
        "web/Card.vue",
        "my dir/a.b.mjs",
        "app/[slug].tsx",
    ]
    result = parse_overview("".join(f"{path}\n  function: run (1×)\n" for path in paths))
    assert list(result["files"]) == paths
    assert result["files"]["src/App.tsx"] == [{"kind": "function", "names": ["run"], "count": 1}]


def test_overview_ignores_notices():
    out = "[code-graph] skipped notes.md\npkg/util.py\n  function: round_money (1×)\n"
    assert list(parse_overview(out)["files"]) == ["pkg/util.py"]


def test_deps_accepts_any_file():
    out = (
        "src/main.mjs\n"
        "  Depends on:\n"
        "    src/Card.vue (4 symbols)\n"
        "    lib/my file (old).rb (1 symbols)\n"
        "    index.php (depth 2)\n"
        "  Depended by:\n"
        "    bin/run (2 symbols)\n"
        "  (no resolved deps; 3 unresolved outgoing)\n"
    )
    assert parse_deps(out) == {
        "file_path": "src/main.mjs",
        "depends_on": [
            {"file_path": "src/Card.vue", "symbols": 4},
            {"file_path": "lib/my file (old).rb", "symbols": 1},
            {"file_path": "index.php", "depth": 2},
        ],
        "depended_by": [{"file_path": "bin/run", "symbols": 2}],
    }


def test_ast_search_paths_with_spaces():
    out = (
        "[code-graph] 6 symbols matched but --limit 5 — raise --limit to see the rest.\n"
        "fn foo  my dir/file.py:3-9  (a)\n"
        "fn Invoice.total  pkg/billing.py:9-10  (self, items)\n"
        "class Invoice  my dir/my file.py:8\n"
    )
    rows = [tuple(row.values()) for row in parse_ast_search(out)]
    assert rows == [
        ("fn", "foo", "my dir/file.py", 3, 9, "(a)"),
        ("fn", "Invoice.total", "pkg/billing.py", 9, 10, "(self, items)"),
        ("class", "Invoice", "my dir/my file.py", 8, 8, ""),
    ]
