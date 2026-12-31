"""Shared utilities for Trellis."""

import json
import os
import re
import sqlite3
import stat
from pathlib import Path
from typing import Dict, Optional, Tuple


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    """Remove the colour codes the engine writes to its log."""
    return _ANSI.sub("", text)


def get_trellis_data_dir() -> Path:
    """Get the trellis data directory for storing project indexes.

    Uses TRELLIS_DATA_DIR environment variable if set, otherwise ~/.trellis
    """
    data_dir = os.environ.get("TRELLIS_DATA_DIR")
    if data_dir:
        return Path(data_dir).expanduser().resolve()
    return Path.home() / ".trellis"


def _is_junction(path: Path) -> bool:
    """Check if a path is a Windows junction."""
    if os.name != "nt":
        return False
    try:
        return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def get_code_graph_path(project_path: Path) -> Path:
    """Get the path where .code-graph should be stored.

    The index lives in the project directory itself (`<repo>/.code-graph`) —
    code-graph-mcp resolves the DB path from the project root and refuses
    symlinked directories (v0.37+). Legacy symlinks/junctions into the
    trellis data directory are removed; a stale index is wiped and rebuilt
    by code-graph-mcp on first open anyway (INDEX_VERSION bump).

    Args:
        project_path: Path to the project repository

    Returns:
        Path to the .code-graph directory
    """
    project_path = project_path.resolve()
    code_graph_dir = project_path / ".code-graph"

    if code_graph_dir.is_symlink():
        try:
            code_graph_dir.unlink()
        except OSError:
            pass  # locked: mkdir below tolerates the existing link
    elif os.name == "nt" and _is_junction(code_graph_dir):
        try:
            code_graph_dir.rmdir()  # removing a junction removes only the link
        except OSError:
            pass

    if code_graph_dir.is_file() and not code_graph_dir.is_symlink():
        # Typically a committed symlink (git mode 120000) checked out as a
        # text file, e.g. on Windows without core.symlinks.
        raise RuntimeError(
            f"{code_graph_dir} is a file, not the index directory (often a committed "
            "symlink checked out as text). Remove it (and `git rm --cached .code-graph`), "
            "then re-sync the project."
        )
    code_graph_dir.mkdir(parents=True, exist_ok=True)
    if code_graph_dir.is_symlink() or _is_junction(code_graph_dir):
        raise RuntimeError(
            f"Refusing to use symlinked/junction .code-graph directory: {code_graph_dir}. "
            "Remove the link and re-sync the project."
        )
    _record_project(project_path)
    return code_graph_dir


def _record_project(project_path: Path) -> None:
    """Record a project in the trellis data dir so the UI can list it.

    Writes ~/.trellis/projects/<name>/project.json with the repo path. The
    code graph itself no longer lives there (see get_code_graph_path), but
    notes and this registry stay centralized.

    Does nothing when the repo is already registered under any id (so a sync
    with --project-id lists the project once, not also under its folder
    name), or when TRELLIS_MANAGED_PROJECTS_ONLY=1 (an integrating backend
    then owns the registry and only explicit registrations count).
    """
    try:
        if any(part.startswith("_MEI") for part in project_path.parts):
            # PyInstaller temp extraction dir — never a real project.
            return
        if os.environ.get("TRELLIS_MANAGED_PROJECTS_ONLY") == "1":
            return
        here = os.path.normcase(str(project_path))
        if any(os.path.normcase(path) == here for path in list_registered_projects().values()):
            return
        project_dir = get_trellis_data_dir() / "projects" / project_path.name
        project_dir.mkdir(parents=True, exist_ok=True)
        marker = project_dir / "project.json"
        payload = {"path": str(project_path)}
        if not marker.exists() or marker.read_text(encoding="utf-8") != json.dumps(
            payload
        ):
            marker.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def register_project(project_id: str, repo_path) -> None:
    """Explicitly map a project_id to a repo path in the registry (~/.trellis/projects/<id>/project.json).

    Unlike _record_project (keyed by repo basename), this records the id the
    agent actually used, so later calls with the same id resolve via the
    registry. Ids that are empty or look like paths fall back to the repo
    basename.
    """
    repo = Path(repo_path).resolve()
    pid = (project_id or "").strip()
    if not pid.strip(".") or "/" in pid or "\\" in pid or ":" in pid:
        pid = repo.name
    try:
        project_dir = get_trellis_data_dir() / "projects" / pid
        project_dir.mkdir(parents=True, exist_ok=True)
        marker = project_dir / "project.json"
        payload = {"path": str(repo)}
        if not marker.exists() or marker.read_text(encoding="utf-8") != json.dumps(
            payload
        ):
            marker.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        pass


def unregister_project(project_id: str) -> bool:
    """Remove a project_id from the registry (inverse of register_project).

    Deletes ~/.trellis/projects/<id>/project.json; the rest of the project's
    data dir (notes, sync status) is left in place unless the caller removes
    it explicitly (see DELETE /projects/{id}?delete_data=true). Path-like ids
    sanitize to nothing (same rule as _sync_status_dir) and unknown ids are
    tolerated. Never touches the repository path itself.
    """
    pid = (project_id or "").strip()
    if not pid.strip(".") or "/" in pid or "\\" in pid or ":" in pid:
        return False
    try:
        marker = get_trellis_data_dir() / "projects" / pid / "project.json"
        if marker.exists():
            marker.unlink()
            return True
    except OSError:
        pass
    return False


def _sync_status_dir(project_id: str) -> Optional[Path]:
    """Registry dir for a sanitized project id, or None when the id cannot be
    sanitized to a safe key (empty or path-like: no repo path to fall back to
    here, unlike register_project)."""
    pid = (project_id or "").strip()
    if not pid.strip(".") or "/" in pid or "\\" in pid or ":" in pid:
        return None
    return get_trellis_data_dir() / "projects" / pid


def write_sync_status(project_id: str, status: dict) -> None:
    """Persist sync progress to ~/.trellis/projects/<sanitized id>/sync_status.json.

    Written atomically (tmp file + os.replace) so readers never see a partial
    JSON document. Skipped silently when the id sanitizes to nothing — a
    status write must never break the sync itself.
    """
    project_dir = _sync_status_dir(project_id)
    if project_dir is None:
        return
    try:
        project_dir.mkdir(parents=True, exist_ok=True)
        target = project_dir / "sync_status.json"
        tmp = project_dir / "sync_status.json.tmp"
        tmp.write_text(json.dumps(status), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def read_sync_status(project_id: str) -> Optional[dict]:
    """Read persisted sync status for a project id.

    Returns the status dict written by write_sync_status, or None when absent
    or unreadable (unknown id, corrupt JSON, path-like id).
    """
    project_dir = _sync_status_dir(project_id)
    if project_dir is None:
        return None
    try:
        return json.loads(
            (project_dir / "sync_status.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return None


def list_registered_projects() -> dict:
    """Return registered projects as {project_id: repo_path}.

    Reads the registry markers written by _record_project. Used by the UI
    project list and to validate that an absolute path is a known project
    before a bridge/indexer is pointed at it.
    """
    projects = {}
    projects_dir = get_trellis_data_dir() / "projects"
    if projects_dir.exists():
        for item in projects_dir.iterdir():
            marker = item / "project.json"
            if not item.is_dir() or not marker.exists():
                continue
            try:
                repo_path = Path(json.loads(marker.read_text(encoding="utf-8"))["path"])
            except (json.JSONDecodeError, KeyError, OSError):
                continue
            projects[item.name] = str(repo_path)
    return projects


def get_notes_path(project_path: Path) -> Path:
    """Get the path where knowledge notes should be stored.

    Notes stay centralized in the trellis data directory
    (~/.trellis/projects/<id>/.trellis/notes) so they are shared across
    checkouts of the same repo and never pollute the project directory.

    Args:
        project_path: Path to the project repository

    Returns:
        Path to the notes directory
    """
    project_path = project_path.resolve()
    notes_dir = get_trellis_data_dir() / "projects" / project_path.name / ".trellis" / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    return notes_dir


_db_path_cache: Dict[Tuple[str, str], Path] = {}


def resolve_code_graph_db(project_path: str) -> Path:
    """Path to the project's code-graph SQLite index (`<repo>/.code-graph/index.db`).

    get_code_graph_path checks for links and writes the registry, so its
    result is cached per project and data directory.
    """
    key = (str(project_path), os.environ.get("TRELLIS_DATA_DIR", ""))
    cached = _db_path_cache.get(key)
    if cached is None or not cached.parent.is_dir():
        cached = get_code_graph_path(Path(project_path)) / "index.db"
        _db_path_cache[key] = cached
    return cached


def has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """True when `table` has `column` (older indexes lack e.g. edges.confidence)."""
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


_TEST_DIRS = {"tests", "test", "__tests__", "spec", "specs"}


def is_test_path(path: str) -> bool:
    """Heuristic: does this repo-relative path hold test code?"""
    parts = path.replace("\\", "/").lower().split("/")
    name = parts[-1]
    stem = name.rsplit(".", 1)[0]
    return (
        any(part in _TEST_DIRS for part in parts[:-1])
        or stem.startswith("test_")
        or stem.endswith(("_test", "_tests"))
        or stem in ("tests", "test", "conftest")
        or ".test." in name
        or ".spec." in name
    )
