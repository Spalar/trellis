# Integrating Trellis into Your Application

Trellis runs as a **sidecar service** next to your app. One process exposes three
surfaces on a single port (`17317` by default):

| Surface | Path | For |
|---|---|---|
| REST API | `/projects`, `/graph/...`, `/feature/...`, `/spec/...`, ... | Your application code |
| MCP endpoint | `/mcp` | AI agents (Claude, Cursor, ...) |
| Visualizer UI | `/` | Humans (served by every mode, no extra deployment) |

The project registry is global, so one Trellis service already answers for every
indexed project — `GET /projects` is the "all active projects" view.

## 1. Run the service

**Docker sidecar (recommended for containerized deployments):**

```bash
docker build -t trellis .
docker run -d --name trellis \
  -e TRELLIS_API_KEY=your-secret \
  -p 17317:17317 \
  -v trellis-data:/data \
  trellis
```

Or with the reference setup in `docker-compose.yml` (includes a one-shot
`trellis sync` example for indexing a repo at deploy time).

**Portable binary (Windows, no Python needed):** unzip the release and run
`trellis.exe api` (headless) or `trellis.exe ui` (with browser UI).

**From source:** `python server.py api` (see `python server.py --help`).

## 2. Register a repository

A repo must be indexed and registered before its data is queryable. Mount the
repo into the container **at the same absolute path you register it under**
(indexes live in `<repo>/.code-graph` and persist with the mount):

```bash
docker run --rm -v trellis-data:/data -v /path/to/my-app:/repos/my-app \
  trellis sync /repos/my-app --project-id my-app
```

After the first sync a file watcher keeps the index fresh automatically;
re-run the sync (with `--incremental`) only after large external changes.

## 3. Consume the API

### Python — `trellis-client` SDK

```bash
pip install ./client   # from the Trellis repo; PyPI distribution planned
```

```python
from trellis_client import TrellisClient

with TrellisClient("http://trellis:17317", api_key="your-secret") as t:
    print(t.list_projects())                 # all projects + index/sync status
    graph = t.graph("my-app")                # modules + functions
    impact = t.impact("my-app", "checkout")  # blast radius of a symbol
```

### Any language — raw REST + OpenAPI

Interactive documentation for every endpoint (with try-it-out) is served at
`/docs` (Swagger UI) and `/openapi.json` while the API runs — generate a typed
client for any language from the spec:

```bash
curl -H "Authorization: Bearer your-secret" http://localhost:17317/projects
# {"projects": [{"id": "my-app", "path": "/repos/my-app",
#                "index_exists": true, "nodes": 1146, "files": 109,
#                "sync": {"state": "completed", ...}}, ...]}
```

### Project metrics, removal, and usage stats

```bash
# Full detail for one project: index stats (nodes/files/modules), sync state,
# spec status, notes count + per-tag counts (e.g. "architecture" notes)
curl -H "Authorization: Bearer your-secret" http://localhost:17317/projects/my-app

# Remove a project from the registry (evicts its engine process).
# Add ?delete_data=true to also delete Trellis-side data (notes).
# The repo itself — including its .code-graph index — is never touched.
curl -X DELETE -H "Authorization: Bearer your-secret" \
  http://localhost:17317/projects/my-app

# MCP usage telemetry: total calls, per-tool counts, error counts,
# and the last 50 calls (timestamp, tool, project, duration, ok)
curl -H "Authorization: Bearer your-secret" http://localhost:17317/stats/usage
```

Usage stats persist across restarts in `TRELLIS_DATA_DIR/usage.json` and are
recorded for every MCP tool call (stdio or HTTP transport alike).

### AI agents — MCP over HTTP

Point any MCP client at `http://<host>:17317/mcp` with the bearer key, e.g. for
Claude Desktop / Cursor add to the client config an HTTP transport entry with
URL `http://localhost:17317/mcp` and header `Authorization: Bearer your-secret`.
The same 20 tools available over stdio then work over the network.

## Authentication & network safety

- **Loopback binds** (`127.0.0.1`, the default): strict — Host/Origin are
  checked against a local allowlist (DNS-rebinding/CSRF defense). If
  `TRELLIS_API_KEY` is unset, a random per-launch token is minted and only the
  served UI page receives it. The bundled release instead keeps one token in
  `<TRELLIS_DATA_DIR>/api-token` (created on first start, printed to stderr)
  so HTTP MCP clients can reuse it across restarts.
- **Network binds** (`0.0.0.0` or a non-loopback IP): Host/Origin checks are
  relaxed (the bearer token is the protection) and the token is **always**
  required — the server refuses to start on a network interface without
  `TRELLIS_API_KEY` set. The UI page (`/`) embeds the key, so it too requires
  credentials: open it as `http://<host>:17317/?token=your-secret` — the page
  then uses that token for its API calls. Without credentials `/` returns 401.
- `TRELLIS_ALLOW_NO_AUTH=true` disables the token check for local development
  only; it has no effect on network binds.
- Known peers can be allowlisted extra-hostname style with
  `TRELLIS_TRUSTED_HOSTS=host1,host2` (applies in both modes).
- **UI availability**: every mode serves the visualizer at `/` (the UI is
  static files inside the service — no separate deployment). For genuinely
  headless API processes, set `TRELLIS_UI=off` and `/` returns 404.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `TRELLIS_API_KEY` | _(random per launch)_ | Stable bearer token for API/MCP clients |
| `TRELLIS_HOST` | `127.0.0.1` | Bind address; non-loopback requires the key |
| `TRELLIS_PORT` | `17317` | Bind port |
| `TRELLIS_DATA_DIR` | `~/.trellis` | Registry / notes / sync status (use a volume in Docker) |
| `TRELLIS_TRANSPORT` | `stdio` | `http` makes the MCP server speak HTTP (used by the image) |
| `TRELLIS_ALLOW_NO_AUTH` | off | Skip token check, loopback binds only |
| `TRELLIS_TRUSTED_HOSTS` | _(empty)_ | Extra allowed Host/Origin names |
| `TRELLIS_UI` | `on` | `off` makes the API headless (no visualizer at `/`) |
| `TRELLIS_PROJECT_ROOTS` | _(empty)_ | Folders `POST /projects` may register repos from (separated by `;` on Windows, `:` elsewhere). Empty keeps REST registration off |
| `TRELLIS_MANAGED_PROJECTS_ONLY` | off | `1`: only explicit registrations count; Trellis never lists a repo under its folder name on its own |
| `TRELLIS_UI_TICKETS` | off | `1`: the UI opens with a single-use `?ticket=` link and the page carries a 30-minute session token, never the key |
| `TRELLIS_PLUGINS` | _(empty)_ | Comma-separated Python modules whose `register(app, core)` adds routes to the API |
| `TRELLIS_SYNC_TIMEOUT` | `3600` | Seconds allowed for an index build |

## Running Trellis behind your own backend

Everything a backend needs to own the project list is built in; no source
patching.

**Register and index.** `POST /projects` with `{"id", "path"}` registers a
repo that lies inside `TRELLIS_PROJECT_ROOTS` and starts a full index in the
background. It answers `202 {"id", "path", "registered": true, "sync": {...}}`.
Poll `GET /projects/{id}` until `sync.state` is `completed` or `failed`.
Errors: `400` bad body/id/path, `403` roots not configured, `413` body too
large. Registering again is safe; a running build is reported, not restarted.

**Re-index.** `POST /graph/{id}/sync?background=true` answers
`202 {"project_id", "started", "sync"}` at once (`started` is false when a
build was already running). Without `background` the call waits and returns
`{"success", "stdout", "stderr"}` as before. A build that was running when the
server stopped is marked `failed` at the next start.

**Unknown projects.** Every project route answers
`404 {"error", "code": "unknown_project"}` for an id that is not registered.
A symbol that is not in the index is still `200` with an `error` field.

**Source.** `GET /projects/{id}/search` returns each hit's `code_content` as
whole lines read from the file. A long one is cut on a line boundary and then
carries `code_lines` (`"12-80 of 12-140"`) and a `more` hint; `source=false`
leaves source out.
`GET /projects/{id}/symbol/{symbol}?from_line=N` returns one symbol with
callers, callees and source, and pages through long source.

**UI links.** With `TRELLIS_UI_TICKETS=1` the key is never accepted in the
address bar. Your backend makes a ticket and redirects the browser to
`/?ticket=<ticket>`; it opens the page once within 60 seconds. A ticket is
`link.<expiry>.<nonce>.<mac>` where `mac` is HMAC-SHA256 under the API key of
`trellis-ui:link:<expiry>:<nonce>` (hex). `src/trellis/ui_ticket.py` is
standard-library only and can be copied: `issue_link(key)`.

**Plugins.** A module named in `TRELLIS_PLUGINS` must define
`register(app, core)`: `app` is the FastAPI app (add routes; the guard already
covers them), `core` is `src.trellis.core` (`get_bridge`, `sync_jobs`, ...). A
plugin that fails to import stops the server at start.
