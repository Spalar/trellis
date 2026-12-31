"""Empty and relative-path project ids are rejected before any path heuristic."""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from starlette.testclient import TestClient

from src.trellis import core
from src.trellis.api import create_api_app
from src.trellis.mcp_server import create_mcp_server

BAD_IDS = ["", "  ", ".", "..", "...", "../..", "../beacon", "..\\..", "a/b", "a\\b", "./a"]
if os.name == "nt":
    BAD_IDS += ["K:", "\\Windows"]


@pytest.fixture
def workdir(monkeypatch, tmp_path):
    """cwd <tmp>/repos/work, where the bad ids would name real directories."""
    cwd = tmp_path / "repos" / "work"
    (cwd / "a" / "b").mkdir(parents=True)
    (tmp_path / "repos" / "beacon").mkdir()
    monkeypatch.chdir(cwd)
    return cwd


@pytest.mark.parametrize("project_id", BAD_IDS)
@pytest.mark.parametrize("allow_unregistered", [False, True])
def test_rejected(workdir, project_id, allow_unregistered):
    with pytest.raises(ValueError, match="Unknown project"):
        core.resolve_project_path(project_id, allow_unregistered)


def test_plain_names_still_resolve(workdir):
    assert core.resolve_project_path("a") == str(workdir / "a")
    if not (core.TRELLIS_ROOT.parent / "beacon").exists():
        assert core.resolve_project_path("beacon") == str(workdir.parent / "beacon")
    assert core.resolve_project_path(str(workdir), allow_unregistered=True) == str(workdir)
    assert core.resolve_project_path("trellis") == str(core.TRELLIS_ROOT)


def test_every_mcp_tool_reports_a_missing_project_id(workdir, monkeypatch):
    import src.trellis.mcp_server as mcp_module

    monkeypatch.setattr(mcp_module, "SYNC_TOOL_ENABLED", True)
    monkeypatch.setattr(mcp_module, "DIFF_ANALYSIS_ENABLED", True)
    mcp = create_mcp_server("0.0.0-test")

    async def call_all():
        answers = {}
        for tool in await mcp.list_tools():
            result = await mcp.call_tool(tool.name, {})
            answers[tool.name] = json.loads(result.content[0].text)
        return answers

    answers = asyncio.run(call_all())
    assert answers.pop("trellis_sync_status") == {"projects": []}  # lists every project
    assert {"trellis_sync", "trellis_analyze_diff", "trellis_get_graph"} <= set(answers)
    for name, answer in answers.items():
        assert "Unknown project ''" in answer.get("error", ""), (name, answer)


def test_core_helpers_do_not_raise(workdir):
    assert "Unknown project '..'" in core.project_sync_summary("..")["error"]
    core.evict_bridge("..")


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/graph/%2e%2e"),
        ("GET", "/spec/%2e%2e"),
        ("POST", "/spec/%2e%2e"),
        ("GET", "/knowledge-graph/%2e%2e"),
        ("GET", "/notes/%2e%2e"),
        ("GET", "/spec/no-such-project"),
    ],
)
def test_rest_routes_answer_json(workdir, tmp_path, monkeypatch, method, path):
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    monkeypatch.setenv("TRELLIS_DATA_DIR", str(data))
    monkeypatch.setattr(core.spec_manager, "base_dir", data)
    client = TestClient(create_api_app("0.0.0-test"), raise_server_exceptions=False)
    resp = client.request(
        method,
        path,
        headers={"Host": "127.0.0.1", "X-Trellis-Token": core.current_token()},
        json={"content": "# x"} if method == "POST" else None,
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "unknown_project"
    assert "Unknown project" in resp.json()["error"]
    assert not list(tmp_path.rglob("project.md"))  # nothing written outside a project


def test_spec_save_bad_body_is_a_json_error(workdir):
    client = TestClient(create_api_app("0.0.0-test"), raise_server_exceptions=False)
    resp = client.post(
        "/spec/a",
        headers={"Host": "127.0.0.1", "X-Trellis-Token": core.current_token()},
        content=b"{not json",
    )
    assert resp.status_code == 500
    assert "error" in resp.json()
