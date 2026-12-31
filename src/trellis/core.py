"""Framework-free shared state and helpers for the Trellis servers.

Holds project-id resolution, the LRU-bounded CodeGraphBridge cache, sync-job
bookkeeping (mirrored to disk), the SpecManager singleton, response-budget
helpers, and the local-HTTP guard (host/origin/token checks) shared by the
MCP, API, and UI entry points. Importing this module must not pull in any
web framework.
"""

from __future__ import annotations

import difflib
import hmac
import importlib
import ipaddress
import json
import os
import re
import secrets
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict
from urllib.parse import parse_qs, urlsplit

from spec_manager import SpecManager

from src.trellis import ui_ticket

if TYPE_CHECKING:
    from src.trellis import CodeGraphBridge

# Repository root (this file lives at src/trellis/core.py).
TRELLIS_ROOT = Path(__file__).resolve().parent.parent.parent

# ------------------------------------------------------------------
# Response guards (token/perf protection for coding agents)
# ------------------------------------------------------------------

# Hard budget for a single MCP tool response. Oversized payloads are rejected
# with guidance instead of being dumped into the agent's context window.
MAX_RESPONSE_CHARS = int(os.environ.get("TRELLIS_MAX_RESPONSE_CHARS", "50000"))

# Per-field truncation limits for potentially huge values.
MAX_CODE_CONTENT_CHARS = 4000
MAX_NOTE_CONTENT_CHARS = 2000


_MIN_LIST_ITEMS = 5  # a trimmed list keeps at least this many entries
_MIN_STRING_CHARS = 500  # a clipped string keeps at least this much
_TRIM_NOTE_CHARS = 700  # room kept for the "_trimmed" note itself
_NARROW_HINT = (
    "Narrow the query (a specific module_path, feature_name or function_path, "
    "or a lower limit) to see the rest; TRELLIS_MAX_RESPONSE_CHARS raises the budget."
)


def _compact(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), default=str)


def dump_json(payload: Any) -> str:
    """Serialize a tool response as compact JSON within MAX_RESPONSE_CHARS.

    Compact separators avoid the ~30-50% token overhead of pretty-printing.
    An oversized dict payload is trimmed, not refused: the longest lists
    lose entries from the tail (tools list best-first), then the longest
    strings are clipped. Scalars and every key stay, and a "_trimmed" entry
    says what was shortened ('callers': '120 of 900') and how to narrow.
    Only a payload that still does not fit becomes a response_too_large error.
    """
    text = _compact(payload)
    if len(text) <= MAX_RESPONSE_CHARS:
        return text
    trimmed = _fit_to_budget(json.loads(text), len(text))
    if trimmed is not None:
        return trimmed
    return json.dumps(
        {
            "error": "response_too_large",
            "size_chars": len(text),
            "limit_chars": MAX_RESPONSE_CHARS,
            "hint": _NARROW_HINT,
        }
    )


def _walk(value: Any, path: str = ""):
    """Yield (path, container, key, child) for every list and string below value."""
    items = value.items() if isinstance(value, dict) else enumerate(value)
    for key, child in items:
        child_path = f"{path}.{key}" if path else str(key)
        if isinstance(child, (list, str)):
            yield child_path, value, key, child
        if isinstance(child, (dict, list)):
            yield from _walk(child, child_path)


def _fit_to_budget(data: Any, size: int) -> "str | None":
    """Shorten lists, then strings, until `data` serializes within budget."""
    if not isinstance(data, dict):
        return None
    budget = MAX_RESPONSE_CHARS - _TRIM_NOTE_CHARS
    cut: Dict[str, str] = {}

    while size > budget:
        lists = [
            (len(_compact(child)), path, child)
            for path, _, _, child in _walk(data)
            if isinstance(child, list) and len(child) > _MIN_LIST_ITEMS
        ]
        if not lists:
            break
        _, path, items = max(lists, key=lambda entry: entry[0])
        total, over = len(items), size - budget
        # Drop from the tail only as many entries as the overflow needs.
        while len(items) > _MIN_LIST_ITEMS and over > 0:
            over -= len(_compact(items.pop())) + 1
        shown = cut.get(path, f"x of {total}").split(" of ")[1]
        cut[path] = f"{len(items)} of {shown}"
        size = len(_compact(data))

    while size > budget:
        strings = [
            (len(child), path, parent, key)
            for path, parent, key, child in _walk(data)
            if isinstance(child, str) and len(child) > _MIN_STRING_CHARS + 100
        ]
        if not strings:
            return None
        length, path, parent, key = max(strings, key=lambda entry: entry[0])
        keep = max(_MIN_STRING_CHARS, length - (size - budget) - 60)
        parent[key] = parent[key][:keep] + f"... [cut, {length} chars total]"
        cut[path] = f"{keep} of {length} chars"
        size = len(_compact(data))

    note = {"reason": f"response exceeded {MAX_RESPONSE_CHARS} chars", "shortened": cut}
    note["hint"] = _NARROW_HINT
    data["_trimmed"] = note
    text = _compact(data)
    return text if len(text) <= MAX_RESPONSE_CHARS else None


def truncate(text: str, limit: int) -> str:
    """Truncate a string field, appending a marker when truncated."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated, {len(text)} chars total]"


def read_source_lines(project_path, file_path: str, start_line, end_line) -> "str | None":
    """Lines start_line..end_line of a repo file, or None when unavailable.

    The engine keeps only the first ~4 KB of a definition in the index, so
    the file is the complete source. Paths that leave the repo are refused.
    """
    if not (file_path and start_line and end_line):
        return None
    root = Path(project_path).resolve()
    try:
        target = (root / file_path).resolve()
        target.relative_to(root)
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return None
    if end_line > len(lines):
        return None  # file changed since it was indexed
    return "\n".join(lines[start_line - 1 : end_line])


def clip_source(code: str, limit: int, first_line: int, from_line: int = 0) -> Dict[str, Any]:
    """Source text cut on a line boundary, with the lines shown and left over.

    `first_line` is the file line of the code's first line; `from_line`
    (a file line, 0 = start) pages into a long definition. When lines are
    left over, "more" names the next from_line, so no part is unreachable.
    """
    lines = code.splitlines()
    last_line = first_line + max(len(lines) - 1, 0)
    start = min(max(from_line or first_line, first_line), last_line)
    shown, used = [], 0
    for line in lines[start - first_line :]:
        if shown and used + len(line) + 1 > limit:
            break
        shown.append(line[:limit])
        used += len(line) + 1
    end = start + len(shown) - 1
    result: Dict[str, Any] = {"code_content": "\n".join(shown)}
    if start > first_line or end < last_line:
        result["code_lines"] = f"{start}-{end} of {first_line}-{last_line}"
    if end < last_line:
        result["more"] = f"call again with from_line={end + 1} for the rest"
    return result


def symbol_line(entry: Dict[str, Any]) -> str:
    """One compact line for a symbol: 'path:start-end type name(sig) -> ret'.

    Accepts engine search rows (file_path/start_line/end_line/signature) and
    Trellis rows (file_path/line, qualified_name). A list of these lines costs
    a fraction of the same rows as JSON objects.
    """
    path = entry.get("file_path") or entry.get("file") or "?"
    start = entry.get("start_line") or entry.get("line")
    end = entry.get("end_line")
    where = f"{path}:{start}" if start else path
    if end and start and end != start:
        where += f"-{end}"
    name = entry.get("qualified_name") or entry.get("name") or "?"
    sig = " ".join(str(entry.get("signature") or "").split())
    if sig and not sig.startswith("("):
        sig = f" {sig}"
    ret = entry.get("return_type")
    kind = entry.get("type") or entry.get("kind")
    return f"{where} {kind + ' ' if kind else ''}{name}{sig}{f' -> {ret}' if ret else ''}"


def project_md_status(project_path) -> Dict[str, str]:
    """Report whether the repo root has a project.md feature spec.

    Feature-level analysis (feature_info, trace_path, feature impacts) depends
    on project.md, so agents must create it when missing.
    """
    path = Path(project_path) / "project.md"
    if path.exists():
        return {"status": "ok", "path": str(path)}
    return {
        "status": "missing",
        "path": str(path),
        "required_action": (
            "project.md is missing. Create it at the repo root before relying on "
            "feature-level analysis. Format (parsed strictly): one "
            "'## Feature: <Name>' section per feature holding a plain-text "
            "description, then '### Decisions' ('- DEC-001: decision (because: "
            "rationale)' with nested '- Constraint: ...'), '### Files' (one glob "
            "per line, e.g. '- src/auth/**') and '### Dependencies' ('- Feature: "
            "<Other>'). Tables and '- **Description**:' layouts are ignored. "
            "Full template: MCP resource trellis://skill."
        ),
    }


def module_entry(m: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a project_map module entry to {path, files, symbols, language}.

    The Rust MCP `project_map` tool reports per-kind counts (functions,
    classes, interfaces_traits, constants, other) and a `languages` list,
    while the CLI fallback parser reports a flat `symbols` count and a
    `language` string. Accept both.
    """
    symbols = m.get("symbols")
    if symbols is None:
        symbols = sum(
            m.get(k, 0) or 0
            for k in (
                "functions",
                "classes",
                "interfaces_traits",
                "constants",
                "other",
            )
        )
    languages = m.get("languages")
    language = (
        ", ".join(str(lang) for lang in languages)
        if languages
        else m.get("language", "")
    )
    return {
        "path": m.get("path", "unknown"),
        "files": m.get("files", 0),
        "symbols": symbols,
        "language": language,
    }


# ------------------------------------------------------------------
# HTTP hardening (CSRF / DNS-rebinding defense for the local server)
# ------------------------------------------------------------------
# The HTTP transports serve on 127.0.0.1 by default. Browser-based attackers
# (malicious websites) can reach localhost servers via simple requests and DNS
# rebinding, so every HTTP request is checked by LocalHttpGuard:
#   1. Host header must be a local hostname — blocks DNS rebinding, and
#      guarantees the token below is only ever served to a local page.
#   2. Token: everything except "/" and "/health" must carry the launch
#      token. TRELLIS_API_KEY is honored as a stable token for MCP-over-HTTP
#      clients; otherwise a random per-launch token is generated and embedded
#      into the served visualizer page (never readable cross-origin, since
#      no CORS headers are ever emitted). TRELLIS_ALLOW_NO_AUTH=true disables
#      the token check entirely (local development only).
#      On trusted-network binds "/" is NOT public: the served page embeds the
#      token, so it requires credentials like everything else. Browsers cannot
#      set headers on navigation, so there "/" also accepts ?token=<key>.
#   3. If an Origin header is present it must be a local origin — blocks
#      cross-site form/fetch CSRF on mutating requests.
#
# Trusted-network mode: when TRELLIS_HOST binds a non-loopback address
# (0.0.0.0/:: or any non-loopback IP — e.g. a Docker sidecar), checks 1 and 3
# are skipped and the bearer token is ALWAYS required (TRELLIS_ALLOW_NO_AUTH
# is ignored). Rebinding/CSRF checks are localhost concerns; on the network
# the token is the only defense, so it cannot be disabled. server.py refuses
# to start in this mode without TRELLIS_API_KEY.
#
# TRELLIS_TRUSTED_HOSTS (comma-separated hostnames/IPs) adds extra allowed
# Host/Origin hostnames on top of the local set in BOTH modes.

http_token = os.environ.get("TRELLIS_API_KEY", "").strip() or secrets.token_hex(16)


def _http_token() -> str:
    """Token enforced by the guard: TRELLIS_API_KEY if set, else launch token."""
    return os.environ.get("TRELLIS_API_KEY", "").strip() or http_token


def page_token() -> str:
    """Token embedded in the served UI page.

    With TRELLIS_UI_TICKETS a short-lived session token stands in for the
    key, so the key itself never reaches a browser.
    """
    token = _http_token()
    return ui_ticket.issue_session(token) if ui_ticket.enabled() else token


def current_token() -> str:
    """Token to embed in the served UI page (TRELLIS_API_KEY or launch token).

    Read dynamically so the page always carries the same token the guard
    enforces, even if TRELLIS_API_KEY appeared after import time.
    """
    return _http_token()


def _local_hostnames() -> set[str]:
    """Hostnames allowed in Host/Origin headers: loopback, bind host, extras."""
    hostnames = {"127.0.0.1", "localhost", "::1"}
    hostnames.add(_bind_host())
    for entry in os.environ.get("TRELLIS_TRUSTED_HOSTS", "").split(","):
        entry = entry.strip().lower()
        if entry:
            hostnames.add(entry)
    return hostnames


def _bind_host() -> str:
    """Configured bind host (TRELLIS_HOST) as a bare lowercase hostname/IP."""
    raw = (os.environ.get("TRELLIS_HOST") or "127.0.0.1").strip()
    if raw in ("::", "*"):
        return raw
    return hostname_of(raw)


def is_non_loopback_host(host: str) -> bool:
    """True for wildcard binds and non-loopback IPs; conservative otherwise."""
    host = (host or "").strip()
    if host in ("0.0.0.0", "::", "*"):
        return True
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        # Unresolvable hostname (e.g. a container name): treat as local.
        return False


def trusted_network_mode() -> bool:
    """True when TRELLIS_HOST binds a non-loopback address (network sidecar)."""
    return is_non_loopback_host(_bind_host())


def _no_auth_enabled() -> bool:
    """TRELLIS_ALLOW_NO_AUTH=true disables the token check (local dev only)."""
    return os.environ.get("TRELLIS_ALLOW_NO_AUTH", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def hostname_of(host_or_origin: str) -> str:
    """Extract a lowercase hostname from a Host header value or an Origin URL."""
    value = (host_or_origin or "").strip()
    if "://" in value:  # Origin header is a URL
        value = urlsplit(value).netloc
    if value.startswith("["):
        return value[1 : value.index("]")].lower()
    return value.rsplit(":", 1)[0].lower()


class LocalHttpGuard:
    """Pure-ASGI guard; safe for streaming responses (unlike BaseHTTPMiddleware)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        path = scope.get("path", "")
        trusted = trusted_network_mode()

        # Trusted-network binds skip Host/Origin checks (rebinding/CSRF are
        # localhost threats); the bearer token is their only defense.
        if not trusted and hostname_of(headers.get("host", "")) not in _local_hostnames():
            await self._reject(send, 403, "Forbidden: untrusted Host header")
            return

        # Paths that never require a token: /health (liveness) in both modes,
        # and "/" (the UI entry) only on loopback binds — the served page
        # embeds the token, and the Host/Origin checks keep that local-only.
        # On trusted-network binds the token must be presented like for any
        # other path; browsers can't set headers on navigation, so "/" also
        # accepts ?token=<key> there.
        public_paths = {"/health"} if trusted else {"/", "/health"}

        if (
            (trusted or not _no_auth_enabled())
            and path not in public_paths
            and not path.startswith("/vendor/")
        ):
            auth = headers.get("authorization", "")
            token = _http_token()
            token_ok = (
                auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], token)
            ) or (
                bool(headers.get("x-trellis-token"))
                and hmac.compare_digest(headers["x-trellis-token"], token)
            )
            tickets = ui_ticket.enabled()
            # The page's session token: good everywhere but the agent tool endpoint.
            if not token_ok and tickets and not path.startswith("/mcp"):
                token_ok = ui_ticket.session_valid(headers.get("x-trellis-token"), token)
            if not token_ok and trusted and path == "/":
                query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
                if tickets:  # a single-use link; the key itself is not accepted in the address
                    token_ok = ui_ticket.redeem_link(query.get("ticket", [""])[0], token)
                else:
                    presented = query.get("token", [""])[0]
                    token_ok = bool(presented) and hmac.compare_digest(presented, token)
            if not token_ok:
                await self._reject(
                    send,
                    401,
                    "Unauthorized: missing or invalid token. Open the Trellis UI "
                    "for an authenticated session, or set TRELLIS_API_KEY.",
                )
                return

        origin = headers.get("origin", "")
        if not trusted and origin and hostname_of(origin) not in _local_hostnames():
            await self._reject(send, 403, "Forbidden: untrusted Origin header")
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send, status: int, message: str):
        body = json.dumps({"error": message}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})


# ------------------------------------------------------------------
# State (initialized once at import time)
# ------------------------------------------------------------------
# SpecManager resolves project IDs to repo paths lazily via the lambda, so
# it can be created before resolve_project_path is defined below.
spec_manager = SpecManager(
    project_resolver=lambda project_id: resolve_project_path(project_id)
)

# Cache bridge instances by project path. Bounded: each bridge owns a
# persistent code-graph-mcp subprocess, so an unbounded cache lets an attacker
# (or careless agent) spawn one subprocess per distinct project id.
_BRIDGE_CACHE_MAX = 8
_bridge_cache: "OrderedDict[str, CodeGraphBridge]" = OrderedDict()

# In-memory sync job state, keyed by sanitized project_id (or the cache_key
# when project_id is empty). Authoritative within this process; mirrored to
# disk (sync_status.json) so headless CLI syncs and server restarts are visible
# too — trellis_sync_status prefers this and falls back to the file.
sync_jobs: Dict[str, dict] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_sync_job(source: str) -> dict:
    """Fresh "running" sync record (see write_sync_status for the shape)."""
    return {
        "state": "running",
        "started_at": now_iso(),
        "finished_at": None,
        "detail": "",
        "nodes": None,
        "files": None,
        "source": source,
    }


def set_sync_job(job_key: str, job: dict) -> None:
    """Record sync state in memory and on disk (best-effort, never raises)."""
    sync_jobs[job_key] = job
    from src.trellis.utils import write_sync_status

    write_sync_status(job_key, job)


def sync_failure_detail(result: Dict[str, Any], limit: int = 2000) -> str:
    """Why a bridge sync failed: the tail of the engine's stderr (or stdout)."""
    from src.trellis.utils import strip_ansi

    text = strip_ansi(result.get("stderr") or result.get("stdout") or "").strip()
    return text[-limit:] or "sync exited without success"


class UnknownProjectError(ValueError):
    """The id names no indexed project (REST: 404, code "unknown_project")."""


def check_project_id(project_id: str) -> None:
    """Reject ids that are empty, only dots, or a relative path (ValueError).

    Joined onto the cwd or the Trellis root's parent they would name that
    directory itself or climb out of it ('' -> the whole repos folder).
    """
    path = Path(project_id)
    if project_id.replace(".", "").strip() and (
        path.is_absolute()
        or not (path.drive or "/" in project_id or "\\" in project_id)
    ):
        return
    raise UnknownProjectError(
        f"Unknown project '{project_id}'. Pass the id of an indexed project "
        "(a plain name, not a relative path). To index one: "
        "trellis sync <repo root> --project-id <id> (headless CLI, run by the operator)"
    )


def _require_registered(resolved: Path) -> None:
    """Reject absolute paths that are not registered projects.

    Without this, an attacker-controlled project id could point the indexer
    at an arbitrary directory (creating .code-graph inside it and spawning
    the indexer with an attacker-chosen cwd).
    """
    from src.trellis.utils import list_registered_projects

    registered = {Path(p).resolve() for p in list_registered_projects().values()}
    if resolved not in registered:
        raise UnknownProjectError(
            f"'{resolved}' is not a registered project. Ask the operator to index it first: `trellis sync <repo_path> --project-id <id>`."
        )


def resolve_project_path(project_id: str, allow_unregistered: bool = False) -> str:
    """Resolve project ID to actual path.

    Searches multiple locations and prefers paths with a .git directory.
    Never resolves to a directory inside the trellis repo to avoid polluting it.
    Absolute paths are honored only for registered projects unless
    allow_unregistered=True (the trellis_sync path, which registers them).
    Empty and relative-path ids are rejected (see check_project_id).
    """
    # In a bundled build TRELLIS_ROOT is the unpack dir, never the Trellis repo.
    if project_id == "trellis" and not getattr(sys, "frozen", False):
        return str(TRELLIS_ROOT)

    check_project_id(project_id)
    path = Path(project_id)
    trellis_root = TRELLIS_ROOT

    if path.is_absolute() and path.exists():
        resolved = path.resolve()
        # Don't allow resolving to inside trellis unless it's trellis itself
        if not _is_inside_trellis(resolved, trellis_root):
            if not allow_unregistered:
                _require_registered(resolved)
            return str(resolved)

    # 0. Registry: a project_id previously synced (trellis_sync records
    # ~/.trellis/projects/<id>/project.json). Authoritative when the id is
    # not a repo dir the server happens to be running next to — without
    # this, note tools read ~/.trellis/projects/<raw id>/ (empty) while
    # sync wrote under the real repo's dir-name key. Also checked before
    # the CWD heuristics below so a stray same-named subdir can't hijack
    # a registered project.
    from src.trellis.utils import list_registered_projects

    registered_path = list_registered_projects().get(project_id)
    if registered_path and Path(registered_path).exists():
        return registered_path

    # Collect all candidate paths (excluding trellis internals). In frozen
    # (PyInstaller) mode the cwd/sibling/parent heuristics are meaningless —
    # TRELLIS_ROOT is a temp _MEIxxx dir — so only the registry and
    # absolute-path handling apply.
    candidates = []

    if not getattr(sys, "frozen", False):
        # 1. Relative to current directory
        if path.exists():
            resolved = path.resolve()
            if not _is_inside_trellis(resolved, trellis_root):
                candidates.append(resolved)

        # 2. Sibling of trellis root (common pattern: repos/ProjectName)
        sibling = trellis_root.parent / project_id
        if sibling.exists() and sibling.resolve() not in candidates:
            candidates.append(sibling.resolve())

        # 3. Parent of current directory
        parent_sibling = Path.cwd().parent / project_id
        if parent_sibling.exists() and parent_sibling.resolve() not in candidates:
            candidates.append(parent_sibling.resolve())

    # 4. Check if user provided absolute path that doesn't exist yet
    if path.is_absolute():
        if not allow_unregistered:
            _require_registered(path.resolve())
        return str(path)

    if not candidates:
        # Unknown id: refuse to fall back to the raw id — CodeGraphBridge
        # would resolve it against the server CWD and create a phantom
        # <cwd>/<id>/.code-graph directory plus a garbage registry entry.
        hint = (
            f'Index it first: trellis sync <repo root> --project-id "{project_id}" '
            "(headless CLI, run by the operator; trellis_sync is not an agent tool)"
        )
        close = difflib.get_close_matches(
            project_id, list_registered_projects().keys(), n=3, cutoff=0.5
        )
        if close:
            raise UnknownProjectError(
                f"Unknown project '{project_id}'. Did you mean: "
                f"{', '.join(close)}? {hint}"
            )
        raise UnknownProjectError(f"Unknown project '{project_id}'. {hint}")

    # Prefer the candidate with a .git directory
    for candidate in candidates:
        if (candidate / ".git").exists():
            return str(candidate)

    # Otherwise return the first candidate
    return str(candidates[0])


def _is_inside_trellis(path: Path, trellis_root: Path) -> bool:
    """Check if a path is inside the trellis repository directory."""
    try:
        path.relative_to(trellis_root)
        return True
    except ValueError:
        return False


def get_bridge(project_id: str, allow_unregistered: bool = False) -> "CodeGraphBridge":
    """Get or create bridge for project (LRU-bounded; evicted bridges close).

    Ids that resolve to the same repo ('my-api', '/home/me/src/my-api')
    share one bridge: two code-graph servers on one index fight over its
    lock, and each one's zombie cleanup kills the other.
    """
    if project_id not in _bridge_cache:
        from src.trellis import CodeGraphBridge

        resolved = Path(resolve_project_path(project_id, allow_unregistered)).resolve()
        same_repo = next(
            (b for b in _bridge_cache.values() if getattr(b, "project_path", None) == resolved),
            None,
        )
        _bridge_cache[project_id] = same_repo or CodeGraphBridge(str(resolved))
        while len(_bridge_cache) > _BRIDGE_CACHE_MAX:
            _old_key, old = _bridge_cache.popitem(last=False)
            if not any(b is old for b in _bridge_cache.values()):
                try:
                    old.close()
                except Exception:
                    pass
    _bridge_cache.move_to_end(project_id)
    return _bridge_cache[project_id]


def evict_bridge(project_id: str) -> None:
    """Evict a cached bridge for project_id, closing its subprocess (if any).

    Tolerates a project_id that was never cached. Used when a project is
    removed so the bridge cache does not hold a stale index handle.
    """
    bridge = _bridge_cache.pop(project_id, None)
    if bridge is None:
        # Cached under another alias of the same repo (id vs path)?
        try:
            resolved = Path(resolve_project_path(project_id, allow_unregistered=True)).resolve()
        except (ValueError, OSError):
            resolved = None
        bridge = next(
            (b for b in _bridge_cache.values() if getattr(b, "project_path", None) == resolved),
            None,
        )
    if bridge is not None:
        for alias in [k for k, b in _bridge_cache.items() if b is bridge]:
            del _bridge_cache[alias]
        try:
            bridge.close()
        except Exception:
            pass


# ------------------------------------------------------------------
# Sync status
# ------------------------------------------------------------------


def _parse_iso(value) -> "datetime | None":
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def sync_guidance(job: dict, index_exists: bool) -> str:
    """One-sentence next-step hint based on sync state and index presence."""
    if job and job.get("state") == "running":
        started = _parse_iso(job.get("started_at"))
        secs = (
            int((datetime.now(timezone.utc) - started).total_seconds())
            if started
            else 0
        )
        return (
            f"Sync is RUNNING (started {secs}s ago). Keep waiting — check this "
            "tool again; do NOT start another sync."
        )
    if job and job.get("state") == "failed":
        return (
            f"Last sync FAILED: {job.get('detail', '')}. Ask the operator to re-run "
            "`trellis sync <repo_path> --project-id <id>`."
        )
    if job and job.get("state") == "completed":
        return "Index ready — proceed with trellis_list_modules etc."
    if not job and not index_exists:
        return (
            "No index yet — ask the operator to run "
            "`trellis sync <repo_path> --project-id <id>`."
        )
    return "Index exists and no sync is running."


# ------------------------------------------------------------------
# Registration and index builds over REST (for integrating backends)
# ------------------------------------------------------------------

_PROJECT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SERVER_BUILD_SOURCES = {"api", "flowstate"}  # builds this server process runs itself


def project_roots() -> list:
    """Folders POST /projects may register repos from.

    TRELLIS_PROJECT_ROOTS, separated by os.pathsep. Empty (the default)
    keeps REST registration off: projects are then indexed by the operator
    with `trellis sync`.
    """
    raw = os.environ.get("TRELLIS_PROJECT_ROOTS", "")
    return [Path(part.strip()).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip()]


def checked_registration(payload: Any) -> tuple:
    """(project id, resolved repo path) from a POST /projects body, or ValueError.

    The path must be an existing directory strictly inside one of
    project_roots(), so the route cannot point the indexer anywhere else.
    """
    if not isinstance(payload, dict) or set(payload) != {"id", "path"}:
        raise ValueError('Send exactly {"id", "path"}.')
    project_id, raw = payload["id"], payload["path"]
    if (
        not isinstance(project_id, str)
        or not _PROJECT_ID_RE.fullmatch(project_id)
        or not project_id.strip(".")
    ):
        raise ValueError("A project id is 1-128 letters, digits, dots, dashes and underscores.")
    if not isinstance(raw, str) or "\0" in raw or len(raw) > 4096 or not Path(raw).is_absolute():
        raise ValueError("The repository path must be absolute.")
    try:
        repo = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("The repository folder does not exist.") from None
    if not repo.is_dir() or not any(root in repo.parents for root in project_roots()):
        raise ValueError("Only a folder inside TRELLIS_PROJECT_ROOTS can be registered.")
    return project_id, repo


def run_index_build(project_id: str, job: dict) -> dict:
    """Full index of a registered project; records the outcome in its sync job.

    Blocking: run it in a worker thread, and only when the project has no
    build running, so one project never has two builds at once.
    """
    bridge = None
    try:
        bridge = get_bridge(project_id)
        result = bridge.sync_project()
        if not result.get("success"):
            detail = (result.get("stderr") or result.get("stdout") or "").strip()
            raise RuntimeError(detail[-300:] or "the index build failed")
        nodes, files = _index_counts(bridge.code_graph_path / "index.db")
        job.update(state="completed", detail="", nodes=nodes or 0, files=files or 0)
    except Exception as error:
        job.update(state="failed", detail=f"{type(error).__name__}: {error}"[:300])
    job["finished_at"] = now_iso()
    set_sync_job(project_id, job)
    if job["state"] == "completed":
        try:  # feature notes from project.md, as the operator's sync does
            from src.trellis.spec_note_sync import sync_feature_notes

            sync_feature_notes(str(bridge.project_path))
        except Exception:
            pass
    return job


def fail_interrupted_builds() -> None:
    """Mark builds a stopped server left "running" on disk as failed.

    Called once at server start, before any build of its own can run, so
    nobody waits forever for a build that died with the previous process.
    Operator CLI syncs run in their own process and are left alone.
    """
    from src.trellis.utils import list_registered_projects, read_sync_status

    for project_id in list_registered_projects():
        job = read_sync_status(project_id)
        if (
            isinstance(job, dict)
            and job.get("state") == "running"
            and job.get("source") in _SERVER_BUILD_SOURCES
        ):
            job.update(
                state="failed",
                detail="the Trellis service stopped during the build",
                finished_at=now_iso(),
            )
            set_sync_job(project_id, job)


def load_plugins(app) -> list:
    """Import each module named in TRELLIS_PLUGINS and call its register(app, core).

    A plugin adds its own routes to the API app and may wrap Trellis
    internals; that is how an integrating product extends the server without
    editing its source. A plugin that fails to load stops the server: a
    half-extended server would quietly lack routes its caller relies on.
    """
    names = [n.strip() for n in os.environ.get("TRELLIS_PLUGINS", "").split(",") if n.strip()]
    for name in names:
        importlib.import_module(name).register(app, sys.modules[__name__])
    return names


def symbol_details(bridge, symbol: str, include_source: bool = True, from_line: int = 0) -> Dict[str, Any]:
    """Location, signature, callers, callees and (paged) source of one symbol.

    Blocking. Source comes from the file, since the index keeps only the
    start of a long definition; see clip_source for paging.
    """
    from src.trellis import graph_queries as gq

    def lines(entries, cap):
        return [f"{c['file_path']}:{c['line']} {c['qualified_name']}" for c in entries[:cap]]

    bridge.ensure_fresh()
    node = bridge.lookup_symbol(symbol)
    file_part, name = gq.split_symbol(symbol)
    if node is None:
        # Not a function/class in the index (a constant, interface, type...):
        # ask upstream, and keep only a hit in the named file.
        node = bridge.upstream_ast_node(name, file_path=file_part or None)
        found_in = (node or {}).get("file_path", "") if isinstance(node, dict) else ""
        if file_part and not (found_in and gq.path_matches(found_in, file_part)):
            node = None
    if not isinstance(node, dict) or not node.get("name"):
        return {"error": f"Function '{symbol}' not found in index"}

    code = node.pop("code_content", None)
    node.pop("source", None)
    if include_source:
        full = read_source_lines(
            bridge.project_path, node.get("file_path"), node.get("start_line"), node.get("end_line")
        )
        code = full if full is not None else code
        if isinstance(code, str):
            node.update(clip_source(code, MAX_CODE_CONTENT_CHARS, node.get("start_line") or 1, from_line))
    if isinstance(node.get("callers"), list):
        callers, callees = node.pop("callers"), node.pop("callees", [])
        node["caller_count"] = len(callers)
        node["callers"] = lines(callers, 15)
        node["callees"] = lines(callees, 30)
        if len(callees) > 30:
            node["callees_truncated"] = True
    return node


def with_source(bridge, rows: Any, include_source: bool = True) -> Any:
    """Search hits with whole-line source read from the file, or without source.

    The engine's own code_content stops mid-line after ~4 KB; here it is cut
    on a line boundary and code_lines says which lines are shown.
    """
    if not isinstance(rows, list):
        return rows
    for row in rows:
        if not isinstance(row, dict) or "code_content" not in row:
            continue
        code = row.pop("code_content")
        if not include_source:
            continue
        full = read_source_lines(
            bridge.project_path, row.get("file_path"), row.get("start_line"), row.get("end_line")
        )
        code = full if full is not None else code
        if isinstance(code, str):
            row.update(clip_source(code, MAX_CODE_CONTENT_CHARS, row.get("start_line") or 1))
    return rows


def _index_counts(db_path: Path) -> tuple:
    """(nodes, files) as the engine's index status reports them, read from the DB.

    Reading the file keeps a status listing from starting an engine process
    and file watcher per project. (None, None) when the index is unreadable
    right now, e.g. mid-write.
    """
    import sqlite3
    from contextlib import closing

    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            nodes = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
            files = conn.execute(
                "SELECT COUNT(*) FROM files WHERE path NOT LIKE '<%>'"
            ).fetchone()[0]
        return nodes, files
    except sqlite3.Error:
        return None, None


def project_sync_summary(project_id: str) -> dict:
    """Per-project sync status summary. Blocking — call via asyncio.to_thread."""
    from src.trellis.utils import list_registered_projects, read_sync_status

    try:
        repo = resolve_project_path(project_id)
    except ValueError as e:
        return {"error": str(e)}

    registered = list_registered_projects().get(project_id)
    db_path = Path(repo) / ".code-graph" / "index.db"
    index_exists = db_path.exists()
    nodes, files = _index_counts(db_path) if index_exists else (None, None)

    job = sync_jobs.get(project_id) or read_sync_status(project_id)

    return {
        "project_id": project_id,
        "repo_path": repo,
        "registered": registered is not None,
        "index_exists": index_exists,
        "nodes": nodes,
        "files": files,
        "project_md": project_md_status(repo),
        "sync": job,
        "guidance": sync_guidance(job, index_exists),
    }
