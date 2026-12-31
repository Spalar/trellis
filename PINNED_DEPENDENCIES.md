# Pinned Dependencies

This file documents the exact versions of external dependencies that Trellis ships with.

## code-graph-mcp

| Property | Value |
|----------|-------|
| Repository | https://github.com/Spalar/code-graph-mcp.git |
| Pinned Commit | `b5311e0bacad9d09f1190f7578f9ca4aacb4edfd` |
| Version | `0.205.0` |
| Last Security Review | 2026-12-31, with the upgrade to 0.205.0: `scripts/security_scan.py` (source patterns and `cargo audit`) passed; the upstream diff was not read by hand |

### Why This Version

code-graph-mcp is a critical dependency: it parses source code and builds the SQLite index that all Trellis analysis depends on. We pin an exact commit rather than a tag so that every Trellis release builds against a byte-for-byte known source tree.

### Updating code-graph-mcp

1. Update the submodule to the desired commit:
   ```bash
   cd third_party/code-graph-mcp
   git fetch origin
   git checkout <commit-hash>
   cd ../..
   git add third_party/code-graph-mcp
   ```

2. Run a full security review:
   ```bash
   python scripts/security_scan.py --expected-hash <commit-hash>
   ```

3. Rebuild the binary:
   ```bash
   python scripts/build_bridge.py
   ```

4. Update this file with the new commit hash and version.

5. Run Trellis tests end-to-end, then commit the submodule change before releasing: the release scripts and `security_scan.py` compare the checkout with the commit recorded at `HEAD`, and fail when it differs or has local changes (`--allow-unpinned-engine` turns that into a warning).

### Security Review Checklist

- [ ] `cargo audit` passes with no vulnerabilities
- [ ] Source diff reviewed for network, process, and file-system changes
- [ ] Submodule commit hash matches the hash recorded below
- [ ] Rebuilt binary hash matches the recorded binary hash

### Build Artifacts

| File | Source | Notes |
|------|--------|-------|
| `bin/code-graph-mcp.exe` | Built from `third_party/code-graph-mcp` at pinned commit | Windows x86_64 |
| `bin/version.txt` | Derived from `Cargo.toml` | Human-readable version |

### Security Patches Applied at Build Time

Some build paths update a list of transitive dependencies to their latest compatible versions before compiling. Each crate was added to the list for a security advisory at the time; the pinned `Cargo.lock` may since have caught up. The updates change `Cargo.lock` in the working tree, not the pinned commit:

```bash
cargo update -p quinn-proto      # RUSTSEC-2026-0185
cargo update -p rustls
cargo update -p rustls-webpki    # RUSTSEC-2026-0049, RUSTSEC-2026-0098, RUSTSEC-2026-0099, RUSTSEC-2026-0104
cargo update -p crossbeam-epoch
cargo update -p tar              # RUSTSEC-2026-0067, RUSTSEC-2026-0068
cargo update -p paste            # RUSTSEC-2024-0436 (unmaintained)
cargo update -p anyhow           # RUSTSEC-2026-0190
cargo update -p memmap2          # RUSTSEC-2026-0186
cargo update -p rand             # RUSTSEC-2026-0097
```

Which builds apply them:

| Build | Updates applied |
|-------|-----------------|
| `scripts/build_bridge.py` (engine in the Windows release and local `bin/`) | Yes |
| `Dockerfile` | Yes, but a failed update is ignored. That includes a crate `Cargo.lock` holds in several versions (`rand` at the pinned commit), which only `build_bridge.py` handles |
| `scripts/build_engine_assets.py` (Linux engine assets, `.deb` and `.tar.gz`) | No. It builds with `--locked`, from `Cargo.lock` as checked out |

`scripts/security_scan.py` runs `cargo audit` on `Cargo.lock` as it is in the working tree at that moment: with the updates if `build_bridge.py` ran before, without them on a clean checkout.

### Offline Build

Trellis builds `code-graph-mcp` with `--no-default-features` to disable the `embed-model` feature, which would otherwise download model files from GitHub. This keeps the release fully offline/air-gapped.
