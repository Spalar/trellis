"""Short-lived links into the visualizer, so the API key never reaches a browser.

Enabled with TRELLIS_UI_TICKETS=1. An integrating backend that holds the API
key makes a link ticket (`issue_link`) and sends the browser to
``/?ticket=<ticket>``. The guard lets that ticket open the page once, within
LINK_SECONDS; the page then carries a session token (`issue_session`) where
the key used to be. The page's own calls send that token, which is good for
SESSION_SECONDS and never for the agent tool endpoint (/mcp).

A ticket is ``<kind>.<expiry>.<nonce>.<mac>``: HMAC-SHA256 under the key of
the kind, the expiry (Unix seconds) and a random nonce, so only holders of
the key can make one. Standard library only, so a backend can copy this file.
"""

import hashlib
import hmac
import os
import secrets
import threading
import time

LINK_SECONDS = 60
SESSION_SECONDS = 30 * 60
_used = {}  # nonce -> expiry of link tickets already opened (one server process serves the page)
_lock = threading.Lock()


def enabled() -> bool:
    return os.environ.get("TRELLIS_UI_TICKETS", "").strip().lower() in {"1", "true", "yes", "on"}


def _mac(key: str, kind: str, expires: int, nonce: str) -> str:
    message = f"trellis-ui:{kind}:{expires}:{nonce}".encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def _issue(key: str, kind: str, seconds: int, now=None) -> str:
    if not key:
        raise ValueError("The Trellis key is not set.")
    expires = int((time.time() if now is None else now) + seconds)
    nonce = secrets.token_hex(12)
    return f"{kind}.{expires}.{nonce}.{_mac(key, kind, expires, nonce)}"


def issue_link(key: str, now=None) -> str:
    """A ticket that opens the page once, within LINK_SECONDS."""
    return _issue(key, "link", LINK_SECONDS, now)


def issue_session(key: str, now=None) -> str:
    """The token the page carries on its own calls, good for SESSION_SECONDS."""
    return _issue(key, "session", SESSION_SECONDS, now)


def _check(ticket, key: str, kind: str, longest: int, now: float):
    """(expiry, nonce) of a well-made, unexpired ticket of `kind` under `key`, else None."""
    parts = str(ticket or "").split(".")
    if not key or len(parts) != 4 or parts[0] != kind or not parts[1].isdigit():
        return None
    expires, nonce, mac = int(parts[1]), parts[2], parts[3]
    if not now <= expires <= now + longest:
        return None
    if not hmac.compare_digest(mac, _mac(key, kind, expires, nonce)):
        return None
    return expires, nonce


def session_valid(token, key: str, now=None) -> bool:
    """True for an unexpired session token made with `key`."""
    now = time.time() if now is None else now
    return _check(token, key, "session", SESSION_SECONDS, now) is not None


def redeem_link(ticket, key: str, now=None) -> bool:
    """True the first time an unexpired link ticket made with `key` is shown."""
    now = time.time() if now is None else now
    checked = _check(ticket, key, "link", LINK_SECONDS, now)
    if checked is None:
        return False
    expires, nonce = checked
    with _lock:
        for seen, until in list(_used.items()):
            if until < now:
                del _used[seen]
        if nonce in _used:
            return False
        _used[nonce] = expires
    return True
