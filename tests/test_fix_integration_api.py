"""What an integrating backend needs is built in: registration and background
builds over REST, 404 for unknown projects, plugins, and UI link tickets."""

from __future__ import annotations

import sqlite3
import sys
import time
import types

import pytest
from starlette.testclient import TestClient

from src.trellis import core, ui_ticket, utils
from src.trellis import graph_queries as gq
from src.trellis.api import create_api_app
from src.trellis.ui import create_ui_app

VERSION = "0.0.0-test"


def _headers():
    return {"Host": "127.0.0.1", "X-Trellis-Token": core.current_token()}


@pytest.fixture
def roots(monkeypatch, tmp_path):
    """A worktree root holding one repo; builds are replaced by a recorder."""
    root = tmp_path / "worktrees"
    (root / "shop").mkdir(parents=True)
    monkeypatch.setenv("TRELLIS_PROJECT_ROOTS", str(root))
    monkeypatch.setattr(core, "sync_jobs", {})
    built = []

    def build(project_id, job):
        built.append(project_id)
        job.update(state="completed", nodes=3, files=1, finished_at=core.now_iso())
        core.set_sync_job(project_id, job)

    monkeypatch.setattr(core, "run_index_build", build)
    return root, built


def _wait(predicate):
    deadline = time.time() + 5
    while not predicate() and time.time() < deadline:
        time.sleep(0.02)
    assert predicate()


def test_register_indexes_in_the_background(roots):
    root, built = roots
    with TestClient(create_api_app(VERSION)) as client:
        resp = client.post(
            "/projects", headers=_headers(), json={"id": "shop-1", "path": str(root / "shop")}
        )
        assert resp.status_code == 202
        body = resp.json()
        assert body["id"] == "shop-1" and body["registered"] is True
        assert body["sync"]["source"] == "api"
        _wait(lambda: core.sync_jobs["shop-1"]["state"] == "completed")
    assert built == ["shop-1"]
    assert list(utils.list_registered_projects()) == ["shop-1"]


def test_reregistering_an_id_to_another_folder_replaces_it_and_rebuilds(roots, monkeypatch):
    root, built = roots
    (root / "shop-v2").mkdir()
    evicted = []
    monkeypatch.setattr(core, "evict_bridge", evicted.append)
    with TestClient(create_api_app(VERSION)) as client:
        for count, folder in enumerate(("shop", "shop-v2"), 1):
            body = {"id": "shop-1", "path": str(root / folder)}
            assert client.post("/projects", headers=_headers(), json=body).status_code == 202
            _wait(lambda: len(built) == count)  # the recorder has finished and written its job
            core.set_sync_job("shop-1", core.new_sync_job("api"))  # a build in flight

        same = {"id": "shop-1", "path": str(root / "shop-v2")}
        again = client.post("/projects", headers=_headers(), json=same)
        assert again.json()["sync"]["state"] == "running"  # reported, not restarted
    assert built == ["shop-1", "shop-1"] and evicted == ["shop-1", "shop-1"]
    assert utils.list_registered_projects() == {"shop-1": str(root / "shop-v2")}


def test_registration_is_off_without_roots(monkeypatch, tmp_path):
    monkeypatch.delenv("TRELLIS_PROJECT_ROOTS", raising=False)
    client = TestClient(create_api_app(VERSION))
    resp = client.post("/projects", headers=_headers(), json={"id": "a", "path": str(tmp_path)})
    assert resp.status_code == 403
    assert utils.list_registered_projects() == {}


@pytest.mark.parametrize(
    "payload",
    [
        {"id": "a"},
        {"id": "a", "path": "relative/dir"},
        {"id": "../a", "path": "ROOT/shop"},
        {"id": "..", "path": "ROOT/shop"},
        {"id": "a", "path": "ROOT"},  # the root itself
        {"id": "a", "path": "ROOT/missing"},
        {"id": "a", "path": "OUTSIDE"},
        {"id": "a", "path": "ROOT/shop", "extra": 1},
        [],
    ],
)
def test_bad_registrations_are_refused(roots, tmp_path, payload):
    root, built = roots
    if isinstance(payload, dict) and "path" in payload:
        path = payload["path"].replace("ROOT", str(root)).replace("OUTSIDE", str(tmp_path))
        payload = {**payload, "path": path}
    with TestClient(create_api_app(VERSION)) as client:
        resp = client.post("/projects", headers=_headers(), json=payload)
    assert resp.status_code == 400
    assert built == [] and utils.list_registered_projects() == {}


def test_background_sync_reports_a_running_build_instead_of_starting_another(roots):
    root, built = roots
    utils.register_project("shop-1", root / "shop")
    with TestClient(create_api_app(VERSION)) as client:
        first = client.post("/graph/shop-1/sync?background=true", headers=_headers())
        assert first.status_code == 202 and first.json()["started"] is True
        _wait(lambda: built == ["shop-1"])

        core.set_sync_job("shop-1", core.new_sync_job("api"))  # a build in flight
        second = client.post("/graph/shop-1/sync?background=true", headers=_headers())
        assert second.status_code == 202 and second.json()["started"] is False
        assert second.json()["sync"]["state"] == "running"

        missing = client.post("/graph/nope/sync?background=true", headers=_headers())
        assert missing.status_code == 404 and missing.json()["code"] == "unknown_project"
    assert built == ["shop-1"]


@pytest.mark.parametrize(
    "path",
    [
        "/graph/nope",
        "/projects/nope/search?q=x",
        "/projects/nope/symbol/f",
        "/graph/nope/impact/f",
        "/feature/nope/context/f",
        "/graph/nope/health",
    ],
)
def test_unknown_project_is_404(path):
    resp = TestClient(create_api_app(VERSION)).get(path, headers=_headers())
    assert resp.status_code == 404
    assert resp.json()["code"] == "unknown_project"


class _Bridge:
    """Stands in for the engine bridge in run_index_build."""

    def __init__(self, repo, result):
        self.project_path, self.code_graph_path, self.result = repo, repo / ".code-graph", result

    def sync_project(self):
        return self.result


def test_run_index_build_records_the_outcome(monkeypatch, tmp_path):
    graph = tmp_path / ".code-graph"
    graph.mkdir()
    conn = sqlite3.connect(graph / "index.db")
    conn.executescript(
        "CREATE TABLE nodes(id); CREATE TABLE files(path);"
        "INSERT INTO nodes VALUES (1),(2); INSERT INTO files VALUES ('a.py'),('<external>');"
    )
    conn.close()
    monkeypatch.setattr(core, "sync_jobs", {})

    monkeypatch.setattr(core, "get_bridge", lambda _id: _Bridge(tmp_path, {"success": True}))
    job = core.run_index_build("p", core.new_sync_job("api"))
    assert (job["state"], job["nodes"], job["files"]) == ("completed", 2, 1)
    assert utils.read_sync_status("p")["state"] == "completed"

    failed = {"success": False, "stderr": "engine exploded"}
    monkeypatch.setattr(core, "get_bridge", lambda _id: _Bridge(tmp_path, failed))
    job = core.run_index_build("p", core.new_sync_job("api"))
    assert job["state"] == "failed" and "engine exploded" in job["detail"]


def test_builds_left_running_by_a_stopped_server_are_failed_at_start(tmp_path):
    for project_id, source in (("mine", "api"), ("operator", "cli")):
        utils.register_project(project_id, tmp_path)
        utils.write_sync_status(project_id, core.new_sync_job(source))
    create_api_app(VERSION)
    assert utils.read_sync_status("mine")["state"] == "failed"
    assert utils.read_sync_status("operator")["state"] == "running"  # another process's build


def test_plugins_add_routes_and_a_broken_one_stops_the_server(monkeypatch):
    plugin = types.ModuleType("trellis_test_plugin")

    def register(app, core_module):
        @app.get("/plugin/ping")
        async def ping():
            return {"core": core_module is core}

    plugin.register = register
    monkeypatch.setitem(sys.modules, "trellis_test_plugin", plugin)
    monkeypatch.setenv("TRELLIS_PLUGINS", "trellis_test_plugin")
    resp = TestClient(create_api_app(VERSION)).get("/plugin/ping", headers=_headers())
    assert resp.json() == {"core": True}

    monkeypatch.setenv("TRELLIS_PLUGINS", "trellis_no_such_plugin")
    with pytest.raises(ModuleNotFoundError):
        create_api_app(VERSION)


# --- registry -----------------------------------------------------------


def test_a_repo_registered_under_an_id_is_not_also_listed_by_folder_name(tmp_path):
    repo = tmp_path / "desfut_vuegen"
    repo.mkdir()
    utils.register_project("desfut-vuegen", repo)
    utils.get_code_graph_path(repo)
    assert list(utils.list_registered_projects()) == ["desfut-vuegen"]


def test_an_unregistered_repo_is_still_listed_by_folder_name(tmp_path):
    repo = tmp_path / "solo"
    repo.mkdir()
    utils.get_code_graph_path(repo)
    assert list(utils.list_registered_projects()) == ["solo"]


def test_managed_mode_registers_nothing_on_its_own(monkeypatch, tmp_path):
    monkeypatch.setenv("TRELLIS_MANAGED_PROJECTS_ONLY", "1")
    repo = tmp_path / "solo"
    repo.mkdir()
    utils.get_code_graph_path(repo)
    assert utils.list_registered_projects() == {}


# --- UI link tickets ----------------------------------------------------


@pytest.fixture
def ticketed(monkeypatch):
    monkeypatch.setenv("TRELLIS_HOST", "0.0.0.0")
    monkeypatch.setenv("TRELLIS_API_KEY", "net-secret")
    monkeypatch.setenv("TRELLIS_UI_TICKETS", "1")
    return TestClient(create_ui_app(create_api_app(VERSION), VERSION))


def test_a_link_ticket_opens_the_page_once_and_the_page_never_holds_the_key(ticketed):
    ticket = ui_ticket.issue_link("net-secret")
    page = ticketed.get(f"/?ticket={ticket}")
    assert page.status_code == 200
    assert "net-secret" not in page.text
    assert page.headers["cache-control"] == "no-store"
    assert ticketed.get(f"/?ticket={ticket}").status_code in (401, 403)  # single use

    session = page.text.split('window.TRELLIS_TOKEN = "')[1].split('"')[0]
    assert ui_ticket.session_valid(session, "net-secret")
    assert ticketed.get("/projects", headers={"X-Trellis-Token": session}).status_code == 200


def test_the_key_in_the_address_and_forged_or_expired_tickets_are_refused(ticketed):
    old = ui_ticket.issue_link("net-secret", now=time.time() - 3600)
    for query in ("token=net-secret", f"ticket={ui_ticket.issue_link('other-key')}", f"ticket={old}"):
        assert ticketed.get(f"/?{query}").status_code in (401, 403)
    forged = ui_ticket.issue_session("other-key")
    assert ticketed.get("/projects", headers={"X-Trellis-Token": forged}).status_code in (401, 403)


def test_a_session_token_is_not_good_for_the_agent_endpoint(monkeypatch):
    monkeypatch.setenv("TRELLIS_HOST", "0.0.0.0")
    monkeypatch.setenv("TRELLIS_API_KEY", "net-secret")
    monkeypatch.setenv("TRELLIS_UI_TICKETS", "1")
    client = TestClient(create_api_app(VERSION))
    session = ui_ticket.issue_session("net-secret")
    assert client.get("/mcp", headers={"X-Trellis-Token": session}).status_code in (401, 403)
    assert client.get("/mcp/", headers={"X-Trellis-Token": "net-secret"}).status_code == 404


# --- lookups ------------------------------------------------------------


def _index(tmp_path, rows):
    conn = sqlite3.connect(tmp_path / "index.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT);"
        "CREATE TABLE nodes(id INTEGER PRIMARY KEY, name TEXT, qualified_name TEXT, type TEXT,"
        " file_id INTEGER, start_line INTEGER, end_line INTEGER, signature TEXT, code_content TEXT);"
        "CREATE TABLE edges(source_id INTEGER, target_id INTEGER, relation TEXT);"
    )
    for i, (path, name) in enumerate(rows, 1):
        conn.execute("INSERT INTO files VALUES (?, ?)", (i, path))
        conn.execute(
            "INSERT INTO nodes VALUES (?, ?, ?, 'function', ?, 1, 2, '', '')", (i, name, name, i)
        )
    return conn


def test_an_exact_file_path_wins_over_a_shorter_path_with_the_same_ending(tmp_path):
    conn = _index(tmp_path, [("main.py", "main"), ("tools/main.py", "main")])
    assert [m["file_path"] for m in gq.find_symbol(conn, "tools/main.py:main")] == ["tools/main.py"]
    assert [m["file_path"] for m in gq.find_symbol(conn, "main.py:main")][0] == "main.py"


def test_search_hits_carry_whole_lines_from_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "MAX_CODE_CONTENT_CHARS", 200)
    lines = [f"    step_{i} = compute({i})" for i in range(60)]
    (tmp_path / "big.py").write_text("def big():\n" + "\n".join(lines) + "\n", encoding="utf-8")
    bridge = types.SimpleNamespace(project_path=tmp_path)
    hit = {"name": "big", "file_path": "big.py", "start_line": 1, "end_line": 61,
           "code_content": "def big():\n    step_0 = comp..."}

    [row] = core.with_source(bridge, [dict(hit)])
    assert not row["code_content"].endswith("...")
    assert all(line in ["def big():", *lines] for line in row["code_content"].splitlines())
    assert row["code_lines"].endswith("of 1-61") and "from_line" in row["more"]

    [bare] = core.with_source(bridge, [dict(hit)], include_source=False)
    assert "code_content" not in bare and bare["name"] == "big"
