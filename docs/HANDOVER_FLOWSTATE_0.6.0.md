# Flowstate handover: moving to Trellis 0.6.0

For whoever updates Flowstate's Trellis integration. Paths on the left are in
the Flowstate repo unless they start with `trellis:`.

## What you are doing

Trellis 0.6.0 has built in everything Flowstate used to add by rewriting
Trellis source at image build time. The job is to delete that patching, turn
the built-in versions on with settings, and adjust five call sites.

`docker/patch-trellis-registry.py` **will fail against 0.6.0 on purpose**: its
"already installed" assertions trip because `POST /projects` now exists. Do
not repair the anchors; remove the script.

Nothing in 0.6.0 adds or raises a Python dependency. `requirements.txt` is
byte-identical to the pinned ref, so the hash lock in
`docker/trellis.Dockerfile` needs no change.

## Before you start

- [ ] The Trellis work is committed and you have its commit hash. At the time
      of writing it is uncommitted on branch `fix/review-findings`.
- [ ] The engine fork (`third_party/code-graph-mcp`, branch `trellis-fork`)
      is pushed, because the Dockerfile fetches Trellis with its submodule.
      See "Engine" below.

## Steps

### 1. Pin the new Trellis

`docker/trellis.Dockerfile`, both `ARG TRELLIS_REF=` lines (5 and 85): set to
the new Trellis commit.

### 2. Remove the source patching

In `docker/trellis.Dockerfile`:

- Delete the `RUN --mount=type=bind,source=docker/patch-trellis-registry.py ...`
  step (lines 112-113).
- Delete `docker/patch-trellis-registry.py`.

### 3. Replace the injected modules with one plugin

Today four modules are compiled and copied into `src/trellis/` as
`flowstate_*`. Three of them are no longer needed:

| Flowstate module | Status in 0.6.0 |
|---|---|
| `backend/services/trellis_registration.py` | Built in (`POST /projects`, background builds, failing interrupted builds at start). Delete from the image. |
| `backend/services/trellis_ui_ticket.py` (the copy inside Trellis) | Built in as `trellis:src/trellis/ui_ticket.py`. Keep the backend copy for issuing links; see step 6. |
| `backend/services/trellis_index_provenance.py` | Still yours. Load as a plugin. |
| `backend/services/trellis_scope_impact.py` | Still yours. Load as a plugin. |

Add one small plugin module that Trellis imports at start. It does what the
patch did for provenance and scope impact:

```python
"""Flowstate's additions to the Trellis API (loaded via TRELLIS_PLUGINS)."""
import asyncio
import json

from fastapi import Request
from starlette.responses import JSONResponse


def register(app, core):
    from src.trellis.bridge import CodeGraphBridge

    from .flowstate_provenance import attest_full_sync, read_provenance
    from .flowstate_scope_impact import observe

    # Was: the @attest_full_sync line patched onto CodeGraphBridge.sync_project.
    CodeGraphBridge.sync_project = attest_full_sync(CodeGraphBridge.sync_project)

    @app.get("/projects/{project_id}/index-provenance")
    async def index_provenance(project_id: str):
        try:
            bridge = core.get_bridge(project_id)
        except ValueError:
            return JSONResponse({"error": "Unknown project"}, status_code=404)
        result = await asyncio.to_thread(read_provenance, bridge)
        return JSONResponse({"project_id": project_id, **result})

    @app.post("/projects/{project_id}/scope-impact")
    async def scope_impact(project_id: str, request: Request):
        body = await request.body()
        if len(body) > 16384:
            return JSONResponse({"error": "Scope request exceeds 16 KiB"}, status_code=413)
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict) or set(payload) != {"paths"}:
                raise ValueError()
            bridge = core.get_bridge(project_id)
            result = await asyncio.to_thread(observe, bridge, payload["paths"], project_id)
        except (ValueError, TypeError):
            return JSONResponse(
                {"error": "Use an existing project and bounded literal scope paths"}, status_code=400
            )
        return JSONResponse(result)
```

- Ship it next to the two compiled modules (for example as
  `src/trellis/flowstate_plugin`) and set `TRELLIS_PLUGINS=src.trellis.flowstate_plugin`.
- Trellis still ships no file named `src/trellis/flowstate_*`, so the names
  stay free.
- The built-in background build calls `bridge.sync_project()`, so the wrapped
  method runs for both registration and re-sync.
- A plugin that fails to import stops Trellis at start, with the traceback in
  its log. That replaces the build-time assertion as your early warning.
- The guard middleware already covers plugin routes; the bearer token is
  required as before.

Update `backend/scripts/build_trellis_plugins.sh` and the `COPY` on line 77
to build the plugin and drop `trellis_registration.py` / the ticket module.

### 4. Settings

In the runtime stage `ENV` (line 86) or the compose file:

| Setting | Value | Why |
|---|---|---|
| `TRELLIS_MANAGED_PROJECTS_ONLY` | `1` (already set) | Now read by Trellis itself: nothing is registered except through `POST /projects`. |
| `TRELLIS_PROJECT_ROOTS` | the same folder as `TRELLIS_WORKTREE_DIR` | Turns `POST /projects` on and limits it to that folder. Without it the route answers 403. |
| `TRELLIS_UI_TICKETS` | `1` | Single-use `?ticket=` links; the key is refused in the address bar. |
| `TRELLIS_PLUGINS` | `src.trellis.flowstate_plugin` | Loads step 3's module. |

`TRELLIS_WORKTREE_DIR` is not read by Trellis any more (only your own modules
used it).

### 5. Registration and sync calls (`backend/services/trellis_client.py`)

- **`register_project`** (line 268): same request and same `202` reply shape
  (`id`, `path`, `registered`, `sync`). Two differences:
  - Trellis accepts any folder strictly inside `TRELLIS_PROJECT_ROOTS`. Your
    old route also required the folder to be a direct child with a `.git`
    entry. If you rely on that, check it in the backend before calling.
  - Ids may contain upper case, dots and underscores. `flowstate-<slug>` ids
    are fine as they are.
  - Update the docstring and the "image lacks Flowstate's registration route"
    message: a 403 now means `TRELLIS_PROJECT_ROOTS` is unset.
- **`sync`** (line 285): call `POST /graph/{id}/sync?background=true`. Reply is
  `202 {"project_id", "started", "sync"}`, as before. **Without the query
  parameter the call blocks until the build ends** and returns
  `{"success", "stdout", "stderr"}`.
- Sync records written by Trellis carry `"source": "api"` where yours said
  `"flowstate"`. Search the backend for `"flowstate"` comparisons on that
  field (I found none, but `trellis_state.py` was not read line by line).

### 6. UI links (`backend/services/trellis_ui_ticket.py`)

One line: in `_mac`, the message prefix `flowstate-trellis-ui:` becomes
`trellis-ui:`. Format, lifetimes and the view in
`backend/apps/api/views/trellis.py` are unchanged. Update the expected MAC in
`backend/apps/operations/test_trellis_ui_ticket.py` if it is hard-coded.

### 7. Unknown project is now 404 (was 500)

Every project route answers
`404 {"error": "Unknown project ...", "code": "unknown_project"}` for an
unregistered id. Your client turns that into
`"trellis HTTP 404: {...\"code\": \"unknown_project\"}"`. Four places read any
404 as something else and need an extra check for `unknown_project` first:

| Place | Today a 404 means | Change |
|---|---|---|
| `backend/services/trellis_bridge.py:174` (`trellis_context`) | "no feature context for this symbol" | If the error contains `unknown_project`, report the project as not indexed instead. |
| `backend/services/trellis_bridge.py:188` (`trellis_search_code`) | "Trellis older than 0.4.0" | Same check; the old-version note is otherwise wrong. |
| `backend/services/platform_controls.py:29` and `:52` (`remove_project`) | "already gone", treated as success | No change needed: unknown project is the same outcome. |

A symbol that is not in the index is unchanged: `200` with an `error` field
containing "not found".

### 8. Smoke test

- Listed ids exactly `{"install-check"}`: still true; a repo is listed once,
  under the id you gave.
- `trellis_sync_status` present and `trellis_sync` absent in `tools/list`:
  unchanged.
- Add: `POST /projects` answers 202, and `/?token=<key>` is refused.

## What changes in the data Flowstate reads

- **`GET /health` version is `0.6.0`.** Your version check re-syncs every
  project once. That is wanted here: see "Engine".
- **`GET /projects/{id}/search`**: each hit's `code_content` is now whole
  lines read from the file. A long one is cut on a line boundary and then
  carries `code_lines` (`"12-80 of 12-140"`) and a `more` hint. It used to
  stop part-way with an engine "truncated" marker. Pass `source=false` to get
  hits without source. `GET /projects/{id}/symbol/{symbol}?from_line=N`
  pages through the rest of a long definition.
- **`GET /graph/{id}/impact/{symbol}`**: when the name is defined in several
  places, the reply gains `ambiguity` (a sentence saying which definition the
  graph covers) and `other_definitions`. Pass `path/file.py:name` to pick
  one; an exact path now wins over a shorter path with the same ending.
- **Graph node ids** are `func:<file_path>:<qualified_name>`. Flowstate does
  not read ids; only relevant if that changes.
- **`GET /projects`** no longer starts an engine process per project, so the
  heartbeat's listing is cheap.
- **Agent-facing MCP tools** (not used by Flowstate's backend): oversized
  answers are shortened and labelled `_trimmed` instead of refused.

## Engine

0.6.0 moves the engine from code-graph-mcp 0.184.0 to **0.205.0** (upstream
merged into the `trellis-fork` branch, plus dependency bumps so `cargo audit`
is clean). The engine commit is
`b5311e0bacad9d09f1190f7578f9ca4aacb4edfd`. At the time of writing it exists
only in the local checkout of the fork: it has to be pushed to
`Spalar/code-graph-mcp` before any Docker build can fetch it.

In `docker/trellis.Dockerfile`:

- `ARG ENGINE_SHA=` (line 26): set to the engine commit above.
- `ARG ENGINE_TAG=v0.5.0` (line 27) and the two `ENGINE_SHA256_*` values: these
  download a prebuilt Linux engine from a Trellis release. **No 0.6.0 release
  with Linux engine binaries exists yet**, so either leave the checksums empty
  (the image then compiles the engine from source, slower but correct) or
  publish the binaries first (`trellis: make engine-release`) and fill in tag
  and checksums.
- `docker/prebuilt/` must not hold a `code-graph-mcp-linux-*` built from
  0.184.0; a matching checksum there would silently ship the old engine.
  Today the folder holds only its README.
- The header comment on line 2 names the old commit and versions.

What the engine change means at run time:

- **Every existing index is rebuilt once.** The index format went from v126
  to v146; the engine notices on first open, clears the index and rebuilds it.
  No manual step. Flowstate's version check also triggers a full re-sync of
  every project, so expect one indexing pass per project after the upgrade.
- **Do not run the old and new sidecar against the same snapshots at the same
  time.** Each would see the other's index as the wrong version and rebuild
  it, in a loop. Replace the sidecar; do not run both.
- Call graphs change somewhat: upstream tightened Python call binding across
  these releases, so some caller counts go down (fewer guessed edges).

## Checked, and not checked

Checked on Windows against Trellis 0.6.0:

- Trellis's own suite: 437 tests pass on engine 0.205.0. The fork's storage
  and indexing-pipeline tests pass. `scripts/security_scan.py` passes,
  including `cargo audit`.
- An index written by engine 0.184.0 is rebuilt automatically by 0.205.0.
- A live server driven the way Flowstate drives it (register over REST,
  background build, re-sync, search, symbol paging, impact, 404s, ticket
  link, session token refused on `/mcp`, a plugin route, delete): all checks
  pass against the source tree and against the built executable.

Not checked:

- The Flowstate Docker image was not built, and none of the Flowstate changes
  above were made or run. The plugin code in step 3 is written from reading
  the patch script, not executed against your two modules.
- Linux, and Python 3.10/3.11.
- The single-use and key-refused ticket behaviour is covered by unit tests on
  a network bind; the live run used a loopback bind, where Trellis serves its
  page to local callers by design.
