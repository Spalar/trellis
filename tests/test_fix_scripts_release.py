"""Release-script helpers: engine pin check, version lookup, deploy, scan scope."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_engine_assets  # noqa: E402
import build_release  # noqa: E402
import security_scan  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "core.autocrlf=false"]
    return subprocess.run(
        ["git", *identity, *args], cwd=cwd, check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture
def pinned_repo(tmp_path):
    """A repository whose HEAD records the commit of its engine checkout."""
    engine = tmp_path / "third_party" / "code-graph-mcp"
    engine.mkdir(parents=True)
    _git(engine, "init", "-q")
    for name in ("Cargo.toml", "Cargo.lock", "lib.rs"):
        (engine / name).write_text(name)
    _git(engine, "add", ".")
    _git(engine, "commit", "-qm", "engine")
    sha = _git(engine, "rev-parse", "HEAD")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{sha},third_party/code-graph-mcp")
    _git(tmp_path, "commit", "-qm", "pin")
    return tmp_path, engine, sha


def test_pinned_checkout_passes(pinned_repo):
    root, engine, sha = pinned_repo
    assert build_engine_assets.require_pinned_engine(repo_root=root) == sha
    assert security_scan.verify_commit_hash(engine, sha)


def test_drifted_checkout_fails_unless_allowed(pinned_repo, capsys):
    root, engine, sha = pinned_repo
    _git(engine, "commit", "-q", "--allow-empty", "-m", "drift")
    with pytest.raises(SystemExit, match="not the pinned engine"):
        build_engine_assets.require_pinned_engine(repo_root=root)
    assert not security_scan.verify_commit_hash(engine, sha)

    assert build_engine_assets.require_pinned_engine(True, root) == sha
    assert "UNPINNED ENGINE" in capsys.readouterr().out
    assert security_scan.verify_commit_hash(engine, sha, allow_unpinned=True)


@pytest.mark.parametrize("name", ["lib.rs", "untracked.rs"])
def test_dirty_checkout_fails(pinned_repo, name):
    root, engine, sha = pinned_repo
    (engine / name).write_text("changed")
    with pytest.raises(SystemExit, match=name):
        build_engine_assets.require_pinned_engine(repo_root=root)
    assert not security_scan.verify_commit_hash(engine, sha)


def test_lockfile_updated_by_build_bridge_only_warns(pinned_repo, capsys):
    root, engine, sha = pinned_repo
    (engine / "Cargo.lock").write_text("patched")
    assert build_engine_assets.require_pinned_engine(repo_root=root) == sha
    assert "Cargo.lock differs" in capsys.readouterr().out


def test_get_version_fails_when_missing(tmp_path, monkeypatch):
    server = tmp_path / "server.py"
    monkeypatch.setattr(build_engine_assets, "SERVER_PY", server)
    server.write_text('VERSION = "1.2.3"\n')
    assert build_release.get_version() == "1.2.3"
    server.write_text("VERSION = compute()\n")
    with pytest.raises(SystemExit):
        build_release.get_version()


def test_replace_directory_swaps_contents(tmp_path):
    source, target = tmp_path / "new", tmp_path / "dist" / "trellis"
    source.mkdir()
    (source / "a.txt").write_text("new")
    target.mkdir(parents=True)
    (target / "stale.txt").write_text("old")
    build_release.replace_directory(source, target)
    assert [p.name for p in target.iterdir()] == ["a.txt"]
    assert [p.name for p in target.parent.iterdir()] == ["trellis"]


@pytest.mark.skipif(sys.platform != "win32", reason="open files block renames only on Windows")
def test_deploy_leaves_locked_directory_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(build_release.time, "sleep", lambda _: None)
    out, dist = tmp_path / "out", tmp_path / "dist"
    (out / "trellis").mkdir(parents=True)
    (out / "trellis" / "a.txt").write_text("new")
    (dist / "trellis").mkdir(parents=True)
    (dist / "trellis" / "a.txt").write_text("old")
    (dist / "trellis" / "locked.txt").write_text("old")
    with open(dist / "trellis" / "locked.txt"):
        with pytest.raises(PermissionError, match="locked by a running process"):
            build_release.deploy_to_dist(out, dist, "trellis-v0-test")
        assert (dist / "trellis" / "a.txt").read_text() == "old"
        with pytest.raises(PermissionError):
            build_release.remove_directory_safely(dist / "trellis")


def test_scan_covers_spec_manager_and_skips_itself(tmp_path):
    for rel in ("spec_manager.py", "server.py", "scripts/security_scan.py", "src/m.py"):
        path = tmp_path / rel
        path.parent.mkdir(exist_ok=True)
        path.write_text("import socket\n")
    found = {f.file.as_posix() for f in security_scan.scan_trellis_python(tmp_path).findings}
    assert found == {"spec_manager.py", "server.py", "src/m.py"}
