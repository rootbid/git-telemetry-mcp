# Changelog

All notable project changes are recorded here. Entries retain the short commit
identifier so the history remains auditable against Git.

## [Unreleased]

### Features

- Persistent temporal index (Phase 3). `git_timeline`, `get_session_timeline`
  and ordinal expressions read scrubbed events from a per-repository SQLite
  file in the user cache directory. Reflog appends are read straight from
  `.git/logs/`, and commits are re-read only when refs change. On a
  100k-entry repository, warm p95 latency dropped from 190 ms to 6 ms
  (`git_timeline`), 223 ms to 9 ms (`get_session_timeline`) and 217 ms to
  1.4 ms (ordinal resolution). The index is never authoritative: any failure
  falls back to `git`. New settings: `GIT_TELEMETRY_INDEX`,
  `GIT_TELEMETRY_INDEX_DIR`, `GIT_TELEMETRY_INDEX_MAX_EVENTS`,
  `GIT_TELEMETRY_INDEX_MAX_REPOS`.
- Several server processes can share one index: each reflog file is
  ingested with an atomic compare-and-set on its stored offset, and commits
  are unique by object id. Deleting the index while the server runs makes
  the next call rebuild it instead of writing to the unlinked file.
- `dev_activity` keeps parsed shell history in an incremental in-memory
  index: appended commands are parsed once, and a warm lookup over a 1 MiB
  history takes about 0.2 ms instead of about 13.5 ms. Shell history is never
  written to the on-disk index.
- While the server runs, `watchfiles` watches each open repository's refs
  and reflogs. A change starts a background sync, and idle queries skip the
  stat check. Set `GIT_TELEMETRY_WATCH=0` to disable. `/health` reports index
  and watcher counts. `watchfiles` is now a direct dependency (it was
  already installed with `uvicorn[standard]`).
- `git_timeline` and `get_session_timeline` report `data._meta.index` and
  `data._meta.truncated`.

### Performance

- The serializer gate memoizes scrubbing of short strings (up to 512
  characters, 32k entries per pattern set). Reflog messages and branch names
  repeat heavily, so a 100k-entry repo's `git_timeline` dropped from about
  990 ms to about 110 ms, and a `get_temporal_snapshot` cache hit from about
  900 ms to about 70 ms. Every payload still passes the scrubber.

### Fixes

- The index no longer serves wrong data after a git failure: a timeout or
  error during sync used to read as "no commits", deleting every indexed
  commit and branch and reporting `warm`. Sync now fails, the request falls
  back to git, and the index is left as it was.
- A repository whose `.git/logs`, `logs/refs` or `worktrees` is a symlink is
  no longer followed. The index read reflogs from the link target, which
  could be another repository outside `GIT_TELEMETRY_ALLOWED_ROOTS`.
- Hostile repository files can no longer exhaust memory or hang a request:
  `packed-refs` is read only as a plain, bounded file (a symlink to
  `/dev/zero` grew memory without limit, a FIFO blocked forever), reflogs are
  read at most `GIT_TELEMETRY_INDEX_MAX_READ_BYTES` (16 MiB) at a time keeping
  the newest lines, and a repository with more than 10,000 reflog files falls
  back to git.
- Shell-history appends larger than `GIT_TELEMETRY_MAX_HISTORY_BYTES` are
  read from the tail instead of in full.
- The index file stores no raw ref names or absolute paths: reflog sources
  are keyed by a digest and the git directory is stored as a hash. A branch
  named after a token was previously written to the file unredacted.
- A damaged index file (a corrupt page, not just a garbage file) is deleted
  and rebuilt, and a read that hits one is answered from git. It used to
  raise `DatabaseError` from the tool or keep the broken file forever.
- Parallel first requests for one repository start one watcher and open one
  store. They used to leak the extras.
- In-place rewrites of a reflog that regrow past the old offset are detected
  by hashing the last 4 KiB of the ingested bytes as well as the first.
- Trimming at `GIT_TELEMETRY_INDEX_MAX_EVENTS` only drops reflog and stash
  rows. It used to drop commits too, which made every later ref change
  reload all commits and left old windows empty. A window that reaches into
  trimmed history now reports `_meta.truncated: true`.
- The watcher restarts its recursive watch when `logs/`, `refs/` or
  `worktrees/` appears, so changes in a worktree added after the server
  started are seen. It also checks a few sentinel files, so a query made a
  moment after a commit, before the watch event is delivered, is fresh. It
  does not watch a ref tree with more than
  `GIT_TELEMETRY_WATCH_MAX_DIRS` (2,000) directories, to leave inotify
  watches for the user's other tools.
- `dev_activity` reads the newest end of a shell history larger than
  `GIT_TELEMETRY_MAX_HISTORY_BYTES`. It read the first bytes, the oldest
  commands, so once a history grew past 1 MiB recent windows came back empty.
- Time windows older than the newest 10,000 events are served in full. The
  provider loaded only the newest 10,000 events of the whole history, so on
  a busy repository "last month" silently lost older entries.
- Ordinal expressions such as "2 resets ago" count each HEAD movement once.
  A reset, merge or commit on a branch is logged in both HEAD's and the
  branch's reflog, and both copies were counted.
- Reflog and stash events are timestamped with the time the ref moved, not
  the target commit's date. Checking out an old branch was reported at that
  branch's last commit date, so `git_timeline` and session windows placed
  checkouts and resets in the wrong time range.
- `stash_and_isolate` rewrote the working tree without the
  `GIT_TELEMETRY_ENABLE_DESTRUCTIVE` opt-in that `safe_git_reset` and
  `safe_git_checkout` require, although it is annotated `destructiveHint`.
  It now returns the same disabled-by-default error unless an operator sets
  the variable.
- `initialize` now answers with the client's protocol version when the server
  supports it (2025-03-26 through 2026-07-28), and later responses echo the
  client's `MCP-Protocol-Version` header. Previously the server always
  answered 2026-07-28, and Claude Code, which asks for 2025-11-25, refused to
  connect.
- Confirmation prompts from `safe_git_reset` and `safe_git_checkout` now put
  the confirmation id and the `confirm=true` instruction in the text content,
  and both tools declare `confirm` in their input schema. Clients that predate
  `input_required` results only show the text.
- Secret scrubbing covers credential names with any prefix: `PGPASSWORD`,
  `MYSQL_PWD`, `STRIPE_SECRET_KEY`, `DJANGO_SECRET_KEY`, and `OPENAI_API_KEY`
  with a value in no known token format all leaked through `dev_activity`.
- The `telemetry://history/standup` resource lists each commit once. It
  previously repeated a commit for its HEAD and branch reflog entries and its
  branch tip.
- A rejected `repo_path` now reports why (outside
  `GIT_TELEMETRY_ALLOWED_ROOTS`, not a Git worktree, not a directory, path does
  not exist) instead of "Tool execution failed". The path itself is not echoed,
  and with `GIT_TELEMETRY_ALLOWED_ROOTS` set, any path outside the roots gets
  the same reason whether or not it exists.
- Secret scrubbing ran in quadratic time on long runs of letters or digits.
  A single commit with a 200 KB message kept the server busy for over 12
  minutes, and because scrubbing runs on the event loop, every other client
  waited too. Three patterns (URL credentials, e-mail addresses, and the
  scheme part of URLs) now start only at the beginning of a run and have
  bounded lengths; the same call takes under 3 seconds.
- Paths with spaces or non-ASCII characters were truncated or C-quoted in
  `get_active_context_pack` and `working_dir_delta` (`données/ünïcödé file.txt`
  came back as `file.txt"`). Porcelain v2 status is now parsed by field
  count and Git's C-quoted paths are decoded; names that are not valid UTF-8
  are decoded with replacement characters rather than failing.
- `working_dir_delta` ignored unmerged (conflicted) files. They are listed
  under `unmerged` and counted in the summary.
- On a detached HEAD (mid-rebase, bisect, CI checkouts),
  `get_active_context_pack` said `On ''`. It now says
  `On detached HEAD at <sha>` and sets `state.detached_head`.
  `conflict_prelim_check` failed there with a misleading "must not start with
  '-'" error; it now checks `HEAD` against the target.
- Time ranges that could not be parsed (`banana`, `9999.years.ago`) silently
  became "the last hour". The result's `range` now carries a `warning`
  saying so. `today`, `yesterday`, `this week` and `last week` are now
  understood instead of falling back.
- `stash_and_isolate` now says in its description that it stashes
  immediately, and that `operation` is only a label.
- `trace_file_evolution` blame summaries were wrong for large files.
  `git blame --line-porcelain` repeats every header for every line, so on
  `kernel/sched/core.c` in the Linux repository (11,428 lines, 5 MB of
  output) the 1 MB output limit cut it off and the summary counted 796 lines
  for the top author instead of 3,571, ranking the wrong person second. Blame
  now uses `--incremental`, and if blame times out (MAINTAINERS: 60 s) or
  still overruns the limit, the commit history is returned with a
  `blame_note` instead of failing the whole tool.
- A git command that hit `GIT_TELEMETRY_GIT_TIMEOUT_SECONDS` produced "Tool
  execution failed"; it now says that the time limit was reached.
- Tag, branch and commit names work as time anchors (`since=v7.4-rc7`).
  Only `HEAD~N` worked before; other names fell back to the last hour.
  Revision ranges (`a..b`) are not accepted as anchors.
- Invalid tool arguments are explained by name: missing required arguments,
  wrong types, enum values, and unknown arguments together with the expected
  ones. Values are never echoed, and argument names are echoed only when they
  look like identifiers and contain no secret. Unknown arguments are now
  rejected instead of ignored; `working_dir_delta` declares the
  `exclude_patterns` argument it already read, which also no longer emits a
  stray `--` pathspec per pattern. Claude Code guessed `base`/`head` for `conflict_prelim_check` and,
  told only "Invalid tool arguments", gave up on the tools.
- Calling a tool without `repo_path` when the server's own directory is not a
  usable repository now says to pass the repository's absolute path, and every
  `repo_path` description says so. With this, Claude Code retries with
  `repo_path` itself; a merge question went from 54 s and nine shell commands
  to 18 s through `conflict_prelim_check`.

## [0.2.1] — 2026-12-14

Fixes the MCP Registry publish, which failed for v0.2.0 on PyPI ownership
validation. The PyPI package is unchanged apart from the README line and
version.

### Fixes

- Added the `mcp-name: io.github.rootbid/git-telemetry-mcp` line to the README.
  The registry verifies package ownership with this line in the README that
  PyPI publishes. v0.2.0 on PyPI lacks it, so the registry rejects that
  version; v0.2.1 is the first release it can be registered for.

### Release process

- The publish-mcp workflow checks that the version agrees across
  `pyproject.toml`, `server.json` and `server.py`, and that the README has the
  ownership line, before publishing. A test enforces the same rules in pull
  request CI.
- It waits for the version to appear on PyPI before registering it, which
  removes the race behind the earlier 404 failures.

## [0.2.0] — 2026-12-14

Security hardening and performance release. **Behavior changes:** see
"Breaking changes" below.

### Breaking changes

- `safe_git_reset` and forced `safe_git_checkout` are disabled unless the
  server operator sets `GIT_TELEMETRY_ENABLE_DESTRUCTIVE=1`. Without it they
  return an error and do not run Git.
- Unauthenticated servers (no `GIT_TELEMETRY_AUTH_TOKEN`) reject requests whose
  `Host` header is not a loopback name. Add names with
  `GIT_TELEMETRY_ALLOWED_HOSTS`.
- Checkout and reset targets must name an existing commit. Pathspecs such as
  `.` and values starting with `-` are rejected.
- SSE session ids are always generated by the server; client-supplied ids are
  ignored.

### Security

- Fixed option injection in reset/checkout targets that could overwrite files
  (`--output=`) or read files (`--pathspec-from-file=`) without confirmation.
- Repository-local Git configuration is untrusted: hooks, `core.fsmonitor`,
  external diff/textconv drivers, signature programs, the pager and
  repository-defined filters are disabled or neutralized for every invocation.
- `GIT_TELEMETRY_ALLOWED_ROOTS` now also covers the worktree top level, git
  directory and common directory (gitdir-pointer escape).
- DNS-rebinding protection for unauthenticated servers; chunked request bodies
  are size-limited while streaming; deep JSON and unusual tool names no longer
  cause server errors or header injection.
- `dev_activity` returns one message for every rejected history path, so it no
  longer reveals whether a file exists.
- Redaction covers CLI credentials, `X-*-Key` headers, token-only URLs,
  passwords containing `/`, quoted values with spaces, Google API keys and
  unterminated private keys.
- Startup logs a warning when running without an auth token or with
  destructive operations enabled.
- Release workflow installs a pinned, SHA-256-verified `mcp-publisher`.

### Fixes

- `get_active_context_pack` reports `in_rebase` correctly (it was resolved
  against the server's working directory) and detects `rebase-apply` state.
- `trace_file_evolution` finds stash appearances (`git stash show` does not
  accept a pathspec).
- `explain_uncommitted_drift` returns `directories_touched` in sorted order.
- `stash_and_isolate` is annotated `destructiveHint: true`, matching the code.

### Performance

- Redaction skips strings no pattern can match and resolves the pattern set once
  per call; about 1.5× faster across the tool set on a 20k-commit repository.
- Subprocess output beyond the budget is discarded while streaming.
- History loading is capped and shared between the time resolver and the tool.
- Independent Git commands run concurrently.
- `GIT_TELEMETRY_MAX_CONCURRENT_REQUESTS` (default 8) bounds concurrent tool
  execution.

### Changes merged

- `d3a13d4` — Security hardening and performance (PR #3).
- `7751e29` — Correctness fixes, concurrency bound, pinned publisher (PR #4).

## [0.1.3] — 2026-09-27

Released after reconciling the temporal-engine rebuild and Phase 2 hardening
onto the remote v0.1.2 mainline.

### Temporal engine rebuild

- Rebuilt temporal resolution around `GitTemporalProvider`, which indexes
  reflog, commit, stash, and branch chronology into one bounded normalized event
  stream.
- Added Git-backed revision resolution with `git rev-list --timestamp` for
  `HEAD~N` and `HEAD^N` references.
- Resolved repository ordinals such as `3 pushes ago` and `2 commits ago` from
  the indexed stream, preserving `anchor` provenance alongside timestamp,
  confidence, and `resolved_from`.
- Normalized Git-native expressions such as `1.hour.ago` into ISO-8601 bounds;
  arbitrary natural-language or Git date expressions are no longer passed
  through to `--since`/`--until`.
- Added normalized-bound handling for Git timeline, session timeline, shell
  activity, developer velocity, resources, and temporal snapshots.
- Migrated Git and session timeline chronology to the shared provider stream and
  preserved temporal provenance through timeline and snapshot payloads.
- Added provider, ordinal-anchor, normalized-bound, and regression coverage.

### Phase 2 hardening

- Routed Phase 2 resource windows through the shared temporal resolver.
- Prevented Git-controlled prompt text from breaking untrusted-data delimiters by
  encoding angle brackets in payload content.
- Stopped resource errors and returned resource URIs from echoing caller-selected
  filesystem paths; query-selected repositories still undergo repository
  validation.
- Added malformed-parameter handling and end-to-end HTTP JSON-RPC coverage for
  `resources/list`, `resources/read`, `prompts/list`, and `prompts/get`.
- Preserved bounded resource output and serializer-gated privacy behavior.

### Project maintenance

- Added this complete changelog through the current working state.

## [0.1.1] — 2026-08-07

- `010b5ac` — Added MCP Registry publishing workflow and package metadata,
  including the published server schema and registry manifest.

## Development between v0.1.1 and v0.1.3

These commits are included in the v0.1.3 release.

- `0abbc16` — Fixed MCP Registry publishing metadata and README references.
- `3a77fd5` — Added the Phase 1 temporal engine: fuzzy ranges, sessions, and
  deterministic cache support.
- `7207fef` — Added MCP Resources and Prompts for the 2026 protocol surface.
- `4c57261` — Documented the Phase 2 surface and phased development plan.
- `d901ef1` — Hardened Phase 2 protocol handling and focused surface tests.
- `93d70fc` — Renamed the Phase 2 resource/prompt test module.
- `b9ad0f1` — Hardened server boundaries, privacy scrubbing, subprocess
  isolation, repository/history validation, request limits, and security tests.
- `1a2ce0a` — Finished remediation quality gates and compatibility fixes across
  the server, tools, schemas, CI metadata, and tests.

## [0.1.0] — 2026-08-06

### Foundation

- `b36132a` — Created project scaffolding, packaging metadata, README, Python
  version pin, ignore rules, and locked dependencies.
- `badc4c0` — Implemented the initial Starlette MCP server and first tool
  registry, including Git timeline, working-tree, activity, session, context,
  safety, branch, stash, velocity, conflict, and commit tools.
- `badaded` — Improved core Git timeline, activity, working-tree analysis, and
  tool registration behavior.
- `bfb9f70` — Added workspace checkpoint comparison and temporal snapshot tools.

### Compliance, tests, and privacy

- `8fa7d8d` — Added the pytest harness, ephemeral Git fixtures, CI workflow,
  telemetry envelope/schema validation, tool output contracts, annotations, and
  the initial privacy scrubber.
- `3b71c04` — Added the developer handbook and protocol/tool documentation.
- `e671a8a` — Added the Apache-2.0 license and package license metadata.

### Distribution and security automation

- `cd67ded` — Added PyPI publishing, CodeQL configuration, security scanning,
  and release workflow automation.

## Release references

- `v0.1.0` → `cd67ded`
- `v0.1.1` → `010b5ac`
- `v0.1.2` → `04b9704`
- `v0.1.3` → `b1fd137`
- `v0.2.0` → `307825d`
- `v0.2.1` → release commit created from this tree

[Unreleased]: https://github.com/rootbid/git-telemetry-mcp/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/rootbid/git-telemetry-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/rootbid/git-telemetry-mcp/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/rootbid/git-telemetry-mcp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/rootbid/git-telemetry-mcp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/rootbid/git-telemetry-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/rootbid/git-telemetry-mcp/releases/tag/v0.1.0
