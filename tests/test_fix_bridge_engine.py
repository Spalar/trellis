"""Engine subprocess handling in CodeGraphBridge, against a scripted fake engine."""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from src.trellis import bridge as bridge_module
from src.trellis.bridge import CodeGraphBridge

FAKE_ENGINE = r'''
import json, sys, time
for line in sys.stdin:
    request = json.loads(line)
    tool = request["params"]["name"]
    if tool == "chatty":
        sys.stderr.write("x" * 3000 + "\n"); sys.stderr.flush()
    elif tool == "hang":
        sys.stderr.write("\x1b[32mstuck on lock\x1b[0m\n"); sys.stderr.flush()
        time.sleep(60)
    elif tool == "die":
        sys.stderr.write("fatal: disk full\n"); sys.stderr.flush()
        sys.exit(3)
    text = json.dumps({"tool": tool, "name": "caf\u00e9_\u540d"}, ensure_ascii=False)
    reply = {"jsonrpc": "2.0", "id": request["id"], "result": {"content": [{"type": "text", "text": text}]}}
    sys.stdout.buffer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
'''


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    script = tmp_path / "fake_engine.py"
    script.write_text(FAKE_ENGINE, encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    real_popen = subprocess.Popen

    def popen(cmd, *args, **kwargs):
        if cmd == ["fake-engine"]:
            cmd = [sys.executable, str(script)]
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(bridge_module.subprocess, "Popen", popen)
    b = CodeGraphBridge(str(repo), binary_path="fake-engine")
    yield b
    b.close()


def test_engine_logging_to_stderr_never_blocks_calls(bridge):
    for _ in range(60):  # 180 KB: well past any OS pipe buffer
        assert bridge._call("chatty", timeout=20)["tool"] == "chatty"


def test_engine_output_is_read_as_utf8(bridge):
    assert bridge._call("ok")["name"] == "caf\u00e9_\u540d"


def test_crash_and_timeout_errors_carry_the_engine_log(bridge):
    with pytest.raises(RuntimeError, match=r"closed unexpectedly(?s:.*)fatal: disk full"):
        bridge._call("die")
    with pytest.raises(RuntimeError, match="timed out after 1s") as exc:
        bridge._call("hang", timeout=1)
    assert "stuck on lock" in str(exc.value) and "\x1b" not in str(exc.value)
    assert bridge._call("ok")["tool"] == "ok"  # respawned


def test_call_waiting_behind_a_timeout_gets_a_new_server(bridge):
    """The queued call used to find _proc = None and raise AttributeError."""
    bridge._call("ok")
    errors = []

    def hang():
        try:
            bridge._call("hang", timeout=2)
        except RuntimeError as e:
            errors.append(str(e))

    first = threading.Thread(target=hang)
    first.start()
    deadline = time.time() + 5
    while not bridge._lock.locked() and time.time() < deadline:
        time.sleep(0.01)
    assert bridge._call("ok")["tool"] == "ok"
    first.join()
    assert "timed out" in errors[0]


def test_watcher_timeout_does_not_break_the_call(bridge, monkeypatch):
    real = bridge._rpc_locked

    def rpc(tool_name, **kwargs):
        if tool_name == "start_watch":
            bridge._close_locked()  # what a timeout does
            raise RuntimeError("timed out")
        return real(tool_name, **kwargs)

    monkeypatch.setattr(bridge, "_rpc_locked", rpc)
    assert bridge._call("ok")["tool"] == "ok"


def test_db_locked_notice_stays_off_stdout(bridge, monkeypatch, capsys):
    monkeypatch.setattr(bridge, "_is_db_locked", lambda: True)
    monkeypatch.setattr(bridge, "_kill_zombie_processes", lambda: None)
    bridge._call("ok")
    out, err = capsys.readouterr()
    assert out == ""  # stdout is the MCP stdio channel
    assert "DB is locked" in err


@pytest.mark.parametrize(
    "env, command, expected",
    [
        (None, "rebuild-index", 3600),
        (None, "incremental-index", 3600),
        ("7200", "rebuild-index", 7200),
        ("soon", "rebuild-index", 3600),
        ("0", "rebuild-index", 3600),
        ("7200", "map", 300),
    ],
)
def test_index_writers_get_the_sync_timeout(bridge, monkeypatch, env, command, expected):
    if env is None:
        monkeypatch.delenv("TRELLIS_SYNC_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("TRELLIS_SYNC_TIMEOUT", env)
    seen = {}

    def run(cmd, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(bridge_module.subprocess, "run", run)
    bridge._run_cli(command)
    assert seen["timeout"] == expected
