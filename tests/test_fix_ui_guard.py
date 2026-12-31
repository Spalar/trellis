"""The standalone UI app guards its own "/" page, which embeds the token."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

import server
from src.trellis import core, launcher
from src.trellis.api import create_api_app
from src.trellis.mcp_server import create_mcp_server
from src.trellis.ui import create_ui_app

VERSION = "0.0.0-test"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture
def network(monkeypatch):
    monkeypatch.setenv("TRELLIS_HOST", "0.0.0.0")
    monkeypatch.setenv("TRELLIS_API_KEY", "net-secret")


def _app(with_mcp=False):
    mcp_app = create_mcp_server(VERSION).http_app() if with_mcp else None
    return create_ui_app(create_api_app(VERSION), VERSION, mcp_app=mcp_app)


@pytest.mark.parametrize("with_mcp", [False, True])
def test_network_bind_requires_credentials(network, with_mcp):
    client = TestClient(_app(with_mcp))
    host = {"Host": "trellis:17317"}

    resp = client.get("/", headers=host)
    assert resp.status_code == 401
    assert "net-secret" not in resp.text
    assert client.get("/?token=wrong", headers=host).status_code == 401

    resp = client.get("/", headers={**host, "Authorization": "Bearer net-secret"})
    assert resp.status_code == 200
    assert '<script>window.TRELLIS_TOKEN = "net-secret";</script>' in resp.text
    assert client.get("/?token=net-secret", headers=host).status_code == 200
    assert client.get("/health", headers=host).status_code == 200


def test_loopback_bind_rejects_foreign_host(monkeypatch):
    monkeypatch.delenv("TRELLIS_HOST", raising=False)
    client = TestClient(_app())
    assert client.get("/", headers={"Host": "evil.example:17317"}).status_code == 403
    assert client.get("/", headers={"Host": "127.0.0.1:17317"}).status_code == 200


@pytest.mark.parametrize("command", ["_run_ui", "_run_mcp"])
def test_served_page_is_checked_exactly_once(network, monkeypatch, command):
    """Once, not twice: Flowstate swaps ?token= for a single-use link ticket."""
    served = []
    monkeypatch.setenv("TRELLIS_TRANSPORT", "http")
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: served.append(app))
    getattr(server, command)()
    checks = []
    real = core.parse_qs
    monkeypatch.setattr(core, "parse_qs", lambda query: checks.append(query) or real(query))

    client = TestClient(served[0])
    assert client.get("/").status_code == 401
    checks.clear()
    assert client.get("/?token=net-secret").status_code == 200
    assert checks == ["token=net-secret"]


def test_mcp_over_http_works_behind_the_guard(network):
    accept = {"Accept": "application/json, text/event-stream"}
    # The context manager runs the lifespan the MCP session manager needs.
    with TestClient(_app(with_mcp=True), base_url="http://127.0.0.1:17317") as client:
        assert client.post("/mcp", json=INITIALIZE, headers=accept).status_code == 401
        resp = client.post(
            "/mcp", json=INITIALIZE, headers={**accept, "Authorization": "Bearer net-secret"}
        )
        assert resp.status_code == 200
        assert "trellis-core" in resp.text


def test_token_cannot_break_out_of_the_script(monkeypatch):
    monkeypatch.delenv("TRELLIS_HOST", raising=False)
    monkeypatch.setenv("TRELLIS_API_KEY", 'a"b\\</script><script>alert(1)</script>')
    html = TestClient(_app()).get("/", headers={"Host": "127.0.0.1"}).text
    assert "<script>alert(1)" not in html
    assert r'window.TRELLIS_TOKEN = "a\"b\\\u003c/script>\u003cscript>alert(1)\u003c/script>";' in html


@pytest.mark.parametrize("port", [None, "18000"])
def test_open_browser_uses_the_configured_port(monkeypatch, port):
    if port is None:
        monkeypatch.delenv("TRELLIS_PORT", raising=False)
    else:
        monkeypatch.setenv("TRELLIS_PORT", port)
    opened = []
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(launcher.webbrowser, "open", opened.append)

    class InlineThread:
        def __init__(self, target, daemon):
            self.start = target

    monkeypatch.setattr(launcher.threading, "Thread", InlineThread)
    launcher.open_browser()
    assert opened == [f"http://localhost:{port or '17317'}"]
