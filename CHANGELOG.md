# Changelog

## v0.1.1

Reliability, secret-safety, and lifecycle hardening for the 0.1.0 data plane.

- **Schema versioning + provenance:** schema v2 with transactional, idempotent
  v1→v2 migration (`pinned` column + expiry/blob indexes); newer databases are
  refused with a clear error. Reference envelopes, inspect, and CLI surface the
  owning `source_server`, resolved by longest-prefix ownership rather than a
  string split.
- **Consent durability:** scope files are written atomically (unique temp file,
  fsync, `os.replace`, parent fsync) with POSIX `0600` files and `0700`
  directories. Failed writes leave the previous file intact.
- **Secret safety:** discovery and persisted approvals keep `${VAR}` unresolved;
  resolution happens only at mount time. Missing variables fail before any grant
  is recorded, and resolved secrets are never persisted.
- **Result lifecycle:** `pin`, `unpin`, and `extend` in the manager, MCP tools,
  and CLI, bounded by `max_ttl_seconds`. Pinned results survive cleanup and
  restart but remain explicitly releasable. `stats` exposes `pinned_results`.
- **Downstream timeouts:** optional per-server `timeout_seconds` and
  `init_timeout_seconds`, passed to the FastMCP client. Timeouts name the server
  and tool, never the arguments, and leave no result row or dangling blob.
  One-shot semantics: an init timeout does not consume the grant; a call timeout
  does. No automatic retries.
- **Metrics:** added `virtualization_failures`, `downstream_errors`,
  `downstream_timeouts`, `cleanup_runs`, `cleanup_failures`, `cleaned_results`,
  `unsupported_results`, and `pinned_results`, with cumulative vs current-state
  semantics documented.
- **Read-only diagnostics:** `toolpipe doctor --config` checks database
  accessibility, schema version, `quick_check`, missing blobs, dangling rows,
  refcount mismatches, orphaned blob files, and scope-file permissions. It exits
  non-zero on problems and never repairs or migrates.
- **Concurrency and crash hardening:** explicit `BEGIN IMMEDIATE` write
  transactions serialize multiple managers/connections on one database;
  `busy_timeout` avoids spurious lock failures. Stale atomic temp files older
  than one hour are cleaned at startup. Added concurrency, crash/filesystem,
  read-only-directory, truncated-scope-file, and interrupted-migration tests.
- **Release:** CI matrix on Python 3.11/3.12/3.13 × Linux/macOS; README updated
  with lifecycle commands, timeouts, metrics, diagnostics, migration/downgrade,
  and the literal-`${...}` warning.

## v0.1.0

Initial release: ToolPipe MCP data-plane proxy.

- STDIO proxying of multiple downstream MCP servers with namespaced tools;
  overlapping namespaces resolve by longest prefix.
- Fail-fast TOML config validation (bad sections, unknown keys, bad
  ranges/types) with `${VAR}` environment substitution.
- Output-schema normalization so large responses can become references.
- SQLite + content-hashed blob result store (TTL, refcounts, dedup-aware
  storage limits, blob repair, ref-collision retry).
- Automatic virtualization middleware (JSON + text, compact `res_*` envelopes);
  limit rejections raise a clear `ToolError`.
- Control tools: inspect, read, select (JMESPath), search (iterative walk with
  depth cap and exact truncation), release, pipe.
- Zero-config serve with IDE auto-discovery (Claude Code, Cursor, Codex,
  OpenCode, Zed); first-use consent (once/session/workspace/always) with
  elicitation and approve-tool fallback; scope files with unresolved `${VAR}`.
- Server management tools (pending/approve/add/remove/list) and per-server/tool
  virtualization policies (auto/always/never).
- Direct result piping with literal args, collision detection, single-bump
  reads, and re-virtualization of large target outputs.
- CLI: serve, inspect, results, stats, clean; stderr-only logging.
- Demo producer/analytics pair; 100k-customer acceptance test.
