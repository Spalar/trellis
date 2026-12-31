"""Failed syncs are reported as failed; .code-graph junctions are detected."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import server
import src.trellis as trellis_pkg
import src.trellis.mcp_server as mcp_module
from src.trellis import core
from src.trellis.utils import _is_junction, get_code_graph_path, read_sync_status

FAILED = {"success": False, "stdout": "", "stderr": "\x1b[31mERROR\x1b[0m index.lock is held", "returncode": 1}
OK = {"success": True, "stdout": "done", "stderr": "", "returncode": 0}


@pytest.fixture
def repo(monkeypatch, tmp_path):
    """(empty repo, fake bridge class); set the class's `result` to choose the sync outcome."""
    path = tmp_path / "demo"
    path.mkdir()

    class FakeBridge:
        result = OK

        def __init__(self, project_path):
            self.project_path = Path(project_path)

        def sync_project(self):
            return dict(FakeBridge.result)

        incremental_sync = sync_project

        def health_check(self):
            return {"nodes_count": 5, "files_count": 2}

        def close(self):
            pass

    monkeypatch.setattr(trellis_pkg, "CodeGraphBridge", FakeBridge)
    monkeypatch.setattr(core, "_bridge_cache", type(core._bridge_cache)())
    monkeypatch.setattr(core, "sync_jobs", {})
    return path, FakeBridge


def _trellis_sync(monkeypatch, path, **kwargs):
    monkeypatch.setattr(mcp_module, "SYNC_TOOL_ENABLED", True)
    mcp = mcp_module.create_mcp_server("0.0.0-test")
    args = {"project_id": "demo", "repo_path": str(path), **kwargs}
    return json.loads(asyncio.run(mcp.call_tool("trellis_sync", args)).content[0].text)


@pytest.mark.parametrize("incremental", [False, True])
def test_mcp_sync_failure_is_reported(repo, monkeypatch, incremental):
    path, bridge = repo
    bridge.result = FAILED
    assert _trellis_sync(monkeypatch, path, incremental=incremental) == {"error": "ERROR index.lock is held"}
    job = read_sync_status("demo")
    assert job["state"] == "failed"
    assert job["detail"] == "ERROR index.lock is held"


def test_mcp_sync_success_payload_unchanged(repo, monkeypatch):
    path, _ = repo
    answer = _trellis_sync(monkeypatch, path)
    assert list(answer) == [
        "status", "project_id", "nodes", "files", "message", "sync_details", "feature_notes", "project_md",
    ]
    assert (answer["status"], answer["message"]) == ("ok", "Project synced successfully")
    assert read_sync_status("demo")["state"] == "completed"


@pytest.fixture
def restored_environment():
    """_cli_sync calls launcher.setup_environment, which edits both."""
    env, path = dict(os.environ), list(sys.path)
    yield
    os.environ.clear()
    os.environ.update(env)
    sys.path[:] = path


@pytest.mark.parametrize("result, code", [(FAILED, 1), (OK, 0)])
def test_cli_sync_prints_the_engine_error_on_stderr(repo, restored_environment, capsys, result, code):
    path, bridge = repo
    bridge.result = result
    assert server._cli_sync([str(path), "--project-id", "demo"]) == code
    out, err = capsys.readouterr()
    assert out.splitlines()[-1] == json.dumps({"success": code == 0, "nodes": 5, "files": 2})
    assert err == ("error: ERROR index.lock is held\n" if code else "")


def test_sync_failure_detail_is_bounded_and_never_empty():
    assert core.sync_failure_detail({"stderr": "", "stdout": ""}) == "sync exited without success"
    assert core.sync_failure_detail({"stderr": "x" * 9000 + "end"}).endswith("end")
    assert len(core.sync_failure_detail({"stderr": "x" * 9000})) == 2000


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_junction_is_detected_and_only_the_link_removed(tmp_path):
    target, repo_dir = tmp_path / "target", tmp_path / "repo"
    target.mkdir()
    repo_dir.mkdir()
    (target / "keep.txt").write_text("x")
    link = repo_dir / ".code-graph"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)

    assert _is_junction(link)
    assert not _is_junction(target)
    assert not _is_junction(tmp_path / "missing")

    assert get_code_graph_path(repo_dir) == link
    assert link.is_dir() and not _is_junction(link)
    assert (target / "keep.txt").exists()
