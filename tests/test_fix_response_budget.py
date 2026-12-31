"""Response budgeting: oversized answers are shortened, never thrown away."""

import asyncio
import json
import sqlite3
import sys

import pytest
from fastmcp import Client

from src.trellis import core, usage
from src.trellis.mcp_server import _SERVER_INSTRUCTIONS, create_mcp_server


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setattr(core, "MAX_RESPONSE_CHARS", 4000)


def test_small_payload_is_untouched(budget):
    payload = {"callers": ["a.py:1 f"], "count": 1}
    assert json.loads(core.dump_json(payload)) == payload


def test_oversized_lists_lose_only_their_tail(budget):
    callers = [f"src/pkg/module_{i}.py:{i} caller_{i}" for i in range(400)]
    out = json.loads(core.dump_json({"symbol": "f", "caller_count": 400, "callers": callers}))

    assert out["symbol"] == "f" and out["caller_count"] == 400  # scalars survive
    assert out["callers"] == callers[: len(out["callers"])]  # best-first prefix
    assert out["_trimmed"]["shortened"] == {"callers": f"{len(out['callers'])} of 400"}
    assert len(core.dump_json({"symbol": "f", "callers": callers})) <= 4000
    # No more is cut than the budget requires.
    assert len(json.dumps(out, separators=(",", ":"))) > 3000


def test_the_largest_list_is_cut_first_and_small_ones_are_kept(budget):
    out = json.loads(
        core.dump_json(
            {
                "callers": [f"path/to/file_{i}.py:{i} name_{i}" for i in range(300)],
                "test_callers": ["tests/test_a.py:3 test_a", "tests/test_b.py:9 test_b"],
                "nested": {"decisions": ["DEC-001", "DEC-002"]},
            }
        )
    )
    assert out["test_callers"] == ["tests/test_a.py:3 test_a", "tests/test_b.py:9 test_b"]
    assert out["nested"]["decisions"] == ["DEC-001", "DEC-002"]
    assert list(out["_trimmed"]["shortened"]) == ["callers"]


def test_long_strings_are_clipped_when_lists_are_not_enough(budget):
    out = json.loads(core.dump_json({"id": "n1", "content": "x" * 9000, "tags": ["a"]}))
    assert out["id"] == "n1" and out["tags"] == ["a"]
    assert out["content"].endswith("[cut, 9000 chars total]")
    assert out["_trimmed"]["shortened"]["content"].endswith("of 9000 chars")


def test_untrimmable_payload_still_reports_too_large(budget):
    out = json.loads(core.dump_json({f"key_{i}": i for i in range(2000)}))
    assert out["error"] == "response_too_large"


def test_clip_source_cuts_on_a_line_and_pages_to_the_end():
    code = "\n".join(f"    line_{n} = {n}" for n in range(10, 210))  # file lines 10-209
    seen, from_line = [], 0
    for _ in range(50):
        part = core.clip_source(code, 600, 10, from_line)
        assert len(part["code_content"]) <= 600
        seen += part["code_content"].split("\n")
        if "more" not in part:
            break
        from_line = int(part["more"].split("from_line=")[1].split()[0])
    assert "\n".join(seen) == code  # every line reachable, none split or repeated
    assert core.clip_source(code, 600, 10)["code_lines"].endswith("of 10-209")
    assert core.clip_source("def f():\n    pass", 600, 4) == {"code_content": "def f():\n    pass"}


def test_index_counts_read_the_db_without_an_engine(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".code-graph").mkdir(parents=True)
    conn = sqlite3.connect(repo / ".code-graph" / "index.db")
    conn.executescript(
        "CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT);"
        "CREATE TABLE nodes(id INTEGER PRIMARY KEY, file_id INTEGER);"
        "INSERT INTO files(path) VALUES ('a.py'), ('b.py'), ('<external>');"
        "INSERT INTO nodes(file_id) VALUES (1), (1), (2), (3);"
    )
    conn.commit()
    conn.close()
    from src.trellis.utils import register_project

    register_project("counted", repo)
    monkeypatch.setattr(core, "get_bridge", lambda *a, **k: pytest.fail("engine started"))

    summary = core.project_sync_summary("counted")
    assert (summary["nodes"], summary["files"]) == (4, 2)  # '<external>' is not a file


def test_trellis_id_is_not_the_unpack_dir_in_a_bundled_build(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(ValueError, match="Unknown project"):
        core.resolve_project_path("trellis")


def test_tools_send_one_copy_of_each_response_and_short_instructions():
    async def run():
        async with Client(create_mcp_server("test")) as client:
            tools = await client.list_tools()
            result = await client.call_tool("trellis_sync_status", {}, raise_on_error=False)
            return tools, result

    tools, result = asyncio.run(run())
    # The field is output_schema in fastmcp 4 and outputSchema before it.
    schemas = [getattr(t, "output_schema", None) or getattr(t, "outputSchema", None) for t in tools]
    assert tools and not any(schemas)
    assert result.structured_content is None and result.content[0].text
    assert len(_SERVER_INSTRUCTIONS) < 1500
    for required in ("trellis_sync_status", "trellis_analyze_impact", "trellis://skill", "_trimmed"):
        assert required in _SERVER_INSTRUCTIONS


def test_usage_records_response_size():
    usage.record_call("trellis_get_function", "p", True, 5.0, 1200)
    usage.record_call("trellis_get_function", "p", True, 5.0, 300)
    doc = usage.get_usage()
    assert doc["chars_by_tool"] == {"trellis_get_function": 1500}
    assert doc["last_calls"][-1]["response_chars"] == 300


def test_read_source_lines_returns_the_whole_definition_and_stays_in_the_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "m.py").write_text("a = 1\ndef f():\n    return 2\nb = 3\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("x\ny\n", encoding="utf-8")

    assert core.read_source_lines(repo, "pkg/m.py", 2, 3) == "def f():\n    return 2"
    assert core.read_source_lines(repo, "../secret.txt", 1, 2) is None
    assert core.read_source_lines(repo, "pkg/m.py", 2, 99) is None  # stale line range
    assert core.read_source_lines(repo, "pkg/missing.py", 1, 2) is None
