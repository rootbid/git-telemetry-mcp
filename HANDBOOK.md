# Git Telemetry MCP — Complete User & Developer Handbook

Welcome to the **Git Telemetry MCP Server** handbook. This server provides a **Development Time Machine** for AI assistants, exposing 16 tools that analyze git reflogs, commit histories, working directory state, branch health, and shell commands to provide rich temporal context.

---

## Table of Contents

1. [Protocol Target & Architecture](#1-protocol-target--architecture)
2. [Quick Start & Transport Endpoints](#2-quick-start--transport-endpoints)
3. [MCP Client Integration](#3-mcp-client-integration)
4. [Data Privacy & Forensic Hygiene](#4-data-privacy--forensic-hygiene)
5. [Telemetry Envelope & Schema Standard](#5-telemetry-envelope--schema-standard)
6. [Interactive Confirmation Flow (`input_required`)](#6-interactive-confirmation-flow-input_required)
7. [Comprehensive Tool Reference](#7-tool-reference)
   - [Context & Timeline Tools](#1-context--timeline-tools)
   - [Analysis & Insights Tools](#2-analysis--insights-tools)
   - [Branch & Merge Safety Tools](#3-branch--merge-safety-tools)
   - [Safe Operations Tools](#4-safe-operations-tools)
   - [Commit Generation Tools](#5-commit-generation-tools)
8. [Testing & Verification](#8-testing--verification)

---

## 1. Protocol Target & Architecture

- **Protocol target:** MCP `2026-07-28` focused subset; see the supported-method list below. Unsupported methods return JSON-RPC `-32601` rather than being silently accepted.
- **Transport:** Stateless HTTP JSON-RPC + Server-Sent Events (SSE). SSE state is bounded and in-memory, not a durable session store.
- **Runtime:** Python `>= 3.13` (managed via `uv`)

```
git_telemetry_mcp/
├── __init__.py
├── server.py                 # Starlette server, JSON-RPC dispatch, SSE handler
├── privacy.py                # Secret scrubber (PII/key redaction serializer gate)
├── schema.py                 # telemetry_payload wrapper & outputSchema generator
└── tools/
    ├── __init__.py           # Registry of 16 tools with draft-07 schemas & annotations
    ├── git_timeline.py       # Reflog + commit analysis
    ├── working_dir_delta.py  # Dirty working tree diff stats + entropy
    ├── dev_activity.py       # Shell history correlation
    ├── session_timeline.py   # Unified session timeline
    ├── uncommitted_drift.py  # Architectural direction summary
    ├── file_evolution.py     # File diff history across commits/stashes
    ├── active_context_pack.py # Prompt-optimized context pack
    ├── safe_operations.py    # safe_git_reset, safe_git_checkout (confirmation flows)
    ├── stash_isolate.py      # Pre-operation stash isolation
    ├── stale_branches.py     # Merged and inactive branch scanner
    ├── smart_commit.py       # Conventional Commits inference
    ├── developer_velocity.py # Code churn and commit frequency
    ├── conflict_check.py     # Dry-run merge conflict detection
    ├── temporal_snapshot.py  # Aggregated temporal snapshot
    └── compare_checkpoints.py# Multi-checkpoint diff comparison
```

### Temporal Index

`git_timeline`, `get_session_timeline` (and the `telemetry://` resources built on it), and ordinal time expressions such as `"3 checkouts ago"` read from a persistent per-repository index instead of re-scanning the reflog with `git` on every call. On a repository with 100k reflog entries, a warm `git_timeline` answers in about 5 ms (p95) instead of about 1 s.

- **What is stored:** reflog, commit, stash and branch events, each scrubbed with the same secret and path patterns as the serializer gate before it is written. Nothing unscrubbed is kept on disk. Every response still passes the serializer gate.
- **Where:** `${XDG_CACHE_HOME:-~/.cache}/git-telemetry-mcp/index/<hash>.sqlite3`, one file per git directory, in a `0700` directory with `0600` files. Nothing is written into the repository.
- **How it stays current:** before each query, appended reflog lines are read directly from `.git/logs/` (no subprocess). Commits and branches are re-read only when refs change, and only commits the index has not seen are fetched. Rewritten reflogs (`git reflog expire`, `gc`, deleted branches) are re-ingested.
- **Untrusted repositories:** symlinked `logs/`, `logs/refs` and `worktrees/` directories and symlinked or non-regular reflog and `packed-refs` files are ignored, reads are size-bounded, and the index file holds only digests of ref names and of the git directory path. A damaged index file is deleted and rebuilt.
- **Never authoritative:** the index is a cache. Deleting it, or a corrupt file, a schema upgrade or a change to `GIT_TELEMETRY_EXCLUDE_PATTERNS`, rebuilds it on the next call with identical results. Any failure falls back to running `git` directly. Reftable repositories always use the fallback.
- **`data._meta`** on these tools reports `index` (`warm`, `cold`, `unavailable` or `disabled`) and `truncated` (`true` when more than 10,000 events matched and only the newest were returned).
- **Watchers:** while the server runs, `watchfiles` watches each open repository's `logs/`, `refs/`, `packed-refs` and `HEAD` files. A change triggers a background sync, so the next query is already warm. If a watcher is not yet registered, fails, or inotify drops events, queries fall back to the stat check, so correctness never depends on it.
- **Shell history** used by `dev_activity` is indexed in memory only and never written to disk. Appended commands are parsed once per server process.
- **Wiping it:** stop the server and delete the index directory.

| Variable | Default | Effect |
|----------|---------|--------|
| `GIT_TELEMETRY_INDEX` | `1` | Set to `0` to disable the index and always run `git`. |
| `GIT_TELEMETRY_INDEX_DIR` | `${XDG_CACHE_HOME:-~/.cache}/git-telemetry-mcp/index` | Where index files live. If it cannot be used, the index is kept in memory. |
| `GIT_TELEMETRY_INDEX_MAX_EVENTS` | `200000` | Events kept per repository; the oldest are dropped first. |
| `GIT_TELEMETRY_INDEX_MAX_REPOS` | `8` | Repositories kept open at once (least recently used are released). |
| `GIT_TELEMETRY_INDEX_MAX_READ_BYTES` | `16777216` | Most bytes read from one reflog file per sync; a larger file keeps only its newest lines. |
| `GIT_TELEMETRY_WATCH_MAX_DIRS` | `2000` | Repositories whose `refs/`, `logs/` and `worktrees/` hold more directories than this get no watcher (queries still work, via the stat check). |
| `GIT_TELEMETRY_WATCH` | `1` | Set to `0` to disable file watchers. While the server runs, a watcher per open repository lets idle queries skip even the stat check; results are the same either way. |

---

## 2. Quick Start & Transport Endpoints

### Installation & Execution

```bash
# Clone & install dependencies
uv sync

# Run server (default host: 127.0.0.1, port: 8787)
uv run git-telemetry-mcp

# Run dev mode with auto-reload
uv run uvicorn git_telemetry_mcp.server:app --reload --port 8787
```

### Endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/mcp` | POST | Stateless HTTP JSON-RPC 2.0 endpoint |
| `/sse` | GET | Server-Sent Events (SSE) streaming session connection |
| `/health` | GET | Health check returning server version, status, and index counts (`index.repos`, `index.watchers`, `index.unhealthy`; no paths) |

---

## 3. MCP Client Integration

### Claude Desktop / Cursor / OpenCode Config

Add `git-telemetry` to your MCP settings file:

```json
{
  "mcpServers": {
    "git-telemetry": {
      "url": "http://127.0.0.1:8787/mcp"
    }
  }
}
```

For SSE connection, use `http://127.0.0.1:8787/sse`.

---

## 4. Data Privacy & Forensic Hygiene

The server applies a serializer privacy boundary before returning tool payloads. `serialize_telemetry_payload()` scrubs known secret patterns and configured filesystem path patterns from telemetry and prompt context; `repo_checksum` is a one-way correlation value. This is defense in depth, not a guarantee that arbitrary command text, commit content, or repository data is safe to disclose.

Tool-call arguments are validated against each advertised `inputSchema` before a handler executes. Invalid arguments receive JSON-RPC `-32602`; handler failures return a generic error without exception details.

Git-derived text included in prompts is explicitly delimited as untrusted data so commit messages, branch names, and diffs cannot be mistaken for instructions. Do not expose the local development endpoint to an untrusted network without authentication and an appropriate proxy.
### Scrubbed Secret Patterns
- **Private Keys:** PEM, RSA, OpenSSH, EC, PGP blocks
- **Authorization Headers:** `Authorization: Bearer ...`, `Authorization: Basic ...`
- **Embedded Credentials in URLs:** `https://user:pass@domain.com`, `postgres://user:pass@host/db`
- **AWS Keys:** `AKIA...`, `ASIA...`, `aws_secret_access_key`
- **GitHub Tokens:** `ghp_...`, `gho_...`, `github_pat_...`
- **AI Service Keys:** OpenAI `sk-proj-...`, Anthropic `sk-ant-...`
- **SaaS Tokens:** Slack `xoxb-...`, Stripe `sk_live_...`, Google `AIza...`, GitLab, npm, PyPI, JWTs
- **Token-only URLs:** `https://<token>@github.com/...`
- **Credential headers:** `X-Api-Key: ...`, `X-Auth-Token: ...`
- **Command-line credentials:** `--password ...`, `mysql -p...`, `sshpass -p ...`, `curl -u user:pass`
- **Assignments:** `password = "quoted values, including spaces"`, `API_KEY=...`
- **Truncated private keys:** a `BEGIN ... PRIVATE KEY` block with no END line is redacted to the end of the text

### Custom Secret Patterns
You can supply additional custom regex patterns via the `GIT_TELEMETRY_EXCLUDE_PATTERNS` environment variable (comma or newline separated):

```bash
export GIT_TELEMETRY_EXCLUDE_PATTERNS="COMPANY_TOKEN_[A-Z0-9]+,INTERNAL_KEY_.*"
```

### Server Security Configuration

| Variable | Default | Effect |
|----------|---------|--------|
| `GIT_TELEMETRY_AUTH_TOKEN` | unset | Require `Authorization: Bearer <token>`. When unset, only loopback clients with a loopback `Host` header are accepted, and the server logs a warning at startup. |
| `GIT_TELEMETRY_ALLOWED_HOSTS` | unset | Extra comma-separated `Host` names accepted in unauthenticated mode (DNS-rebinding protection). |
| `GIT_TELEMETRY_ALLOWED_ORIGINS` | unset | Comma-separated browser origins to accept; by default only localhost origins. |
| `GIT_TELEMETRY_ALLOWED_ROOTS` | unset | Path-separated roots. The repository path, worktree top level, git directory, and common directory must all lie inside one. |
| `GIT_TELEMETRY_ENABLE_DESTRUCTIVE` | unset | Set to `1` to allow `safe_git_reset`, forced `safe_git_checkout` and `stash_and_isolate`. |
| `GIT_TELEMETRY_MAX_CONCURRENT_REQUESTS` | `8` | Concurrent `tools/call`, `resources/read`, and `prompts/get` executions; excess requests wait. Bounds concurrent Git subprocesses. |
| `GIT_TELEMETRY_MAX_REQUEST_BYTES` | `1000000` | Request body limit, enforced while streaming (including chunked bodies). |
| `GIT_TELEMETRY_GIT_TIMEOUT_SECONDS` | `15` | Per-subprocess deadline. |
| `GIT_TELEMETRY_MAX_OUTPUT_BYTES` | `1000000` | Per-stream subprocess output retained; the rest is discarded. |

Repository-local Git configuration is treated as untrusted. Every Git invocation disables hooks, `core.fsmonitor`, external diff and textconv drivers, signature-verification programs, and the pager, and repository-defined clean/smudge/process filters are neutralized before commands that read the working tree. Refs and branch names supplied by callers must not start with `-`.

---

## 5. Telemetry Envelope & Schema Standard

Every tool handler returns a standardized JSON envelope called `telemetry_payload`.

```json
{
  "timezone_offset": "+00:00",
  "repo_checksum": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "confidence_score": 1.0,
  "data": { ... }
}
```

### Envelope Fields

| Field | Type | Description |
|-------|------|-------------|
| `timezone_offset` | string | Local ISO 8601 offset (e.g. `"+00:00"` or `"-05:00"`) |
| `repo_checksum` | string | SHA-256 hash of the resolved absolute repository path |
| `confidence_score` | float | 0.0 to 1.0 indicator of data accuracy/completeness |
| `data` | object/array | Tool-specific structured result |

### Tool Annotations
Each tool in `tools/list` contains explicit annotations indicating its operational behavior:
- `readOnlyHint` (`boolean`): True if tool only queries state without modifying disk or refs.
- `destructiveHint` (`boolean`): True if tool performs reset/checkout/commit operations that alter git history or working tree.
- `idempotentHint` (`boolean`): True if repeated calls with identical parameters return identical side effects.

---

## 6. Interactive Confirmation Flow (`input_required`)

Destructive operations (`safe_git_reset`, `safe_git_checkout` with `force: true`, `stash_and_isolate`) are **disabled unless the server operator sets `GIT_TELEMETRY_ENABLE_DESTRUCTIVE=1`**. When disabled they return an error without running Git. When enabled they implement a two-round-trip confirmation flow:

1. **Initial Call:** Tool previews affected files/commits, generates a random `confirmation_id`, and returns `resultType: "input_required"`.
2. **User Confirmation:** Client sends a second call providing `confirmation_id` and `confirm: true`. The operation executes and returns the final `telemetry_payload`.

Tokens are single-use, expire after five minutes, and are bound to the operation, repository, target, and mode. Because the token is returned to the same caller that requested the preview, it confirms intent but does not prove a human approved the call; the server-side opt-in is the human control.

---

## 7. Tool Reference

### 1. Context & Timeline Tools

#### `git_timeline`
Analyzes reflogs and commit history over a specified time window to identify branch switches, resets, rebases, and commits.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `since` | string | Yes | Start time (e.g. `"3.hours.ago"`, `"2026-08-01"`) |
  | `until` | string | No | End time (default: `"now"`) |
  | `repo_path` | string | No | Path to git repository (default: cwd) |

- **Sample Request:**
  ```json
  {
    "method": "tools/call",
    "params": {
      "name": "git_timeline",
      "arguments": { "since": "2.hours.ago" }
    }
  }
  ```

#### `get_session_timeline`
Combines reflog events, commit logs, stashes, and file `mtime` attributes to summarize activity during a work session.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `since` | string | Yes | Start time (e.g. `"4.hours.ago"`) |
  | `until` | string | No | End time (default: `"now"`) |
  | `repo_path` | string | No | Path to repository (default: cwd) |

#### `get_active_context_pack`
Aggregates active branch, recent commits, uncommitted modified files, remotes, and merge/rebase state into a prompt-optimized context pack.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `repo_path` | string | No | Path to repository (default: cwd) |

#### `dev_activity`
Correlates zsh/bash shell history with git commits and reflog entries to reconstruct developer commands and workflow.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `since` | string | Yes | Start time (e.g. `"1.day.ago"`) |
  | `until` | string | No | End time (default: `"now"`) |
  | `repo_path` | string | No | Repository path (default: cwd) |
  | `shell_history_path` | string | No | Optional regular file under `GIT_TELEMETRY_ALLOWED_HISTORY_ROOTS` or a detected home history file; rejected paths yield a safe partial result |

History access is intentionally narrow. `shell_history_path` must resolve to a
regular file beneath one of the path-separated directories in
`GIT_TELEMETRY_ALLOWED_HISTORY_ROOTS`, or to a detected history file under the
server process user's home directory. Reads are capped at one MiB by default;
`GIT_TELEMETRY_MAX_HISTORY_BYTES` can lower the limit; when a history is larger, its newest bytes are read. Rejected paths are not
echoed, and successful `history_file` output is passed through serializer path
scrubbing.

#### `get_temporal_snapshot`
The Time Machine entry point. Aggregates `git_timeline`, `working_dir_delta`, and `dev_activity` into a unified temporal window.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `time_range` | string | Yes | Time range string (e.g. `"last 45m"`, `"1.hour.ago"`) |
  | `repo_path` | string | No | Path to repository |
  | `granularity` | string | No | Detail level (default: `"raw"`) |

---

### 2. Analysis & Insights Tools

#### `working_dir_delta`
Summarizes dirty working directory status: staged, unstaged, and untracked changes alongside diff stats and a calculated change entropy score.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `repo_path` | string | No | Path to repository |
  | `include_diff` | boolean | No | Include full diff hunk text (default: `false`) |

#### `explain_uncommitted_drift`
Compares unstaged and staged changes against `HEAD` to summarize architectural trends (new function definitions, dependencies pulled in, refactoring balance).

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `repo_path` | string | No | Path to repository |

#### `trace_file_evolution`
Traces commit history, stashes, and line blame for a specific file to pinpoint where changes or bugs were introduced.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `file_path` | string | Yes | Target file path relative to repo root |
  | `repo_path` | string | No | Repository path |
  | `max_commits` | integer | No | Maximum commits to trace (default: `10`) |

#### `get_developer_velocity`
Calculates code churn (lines added/deleted), top touched files, and commit frequency per day over a time range.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `since` | string | Yes | Start time (e.g. `"7.days.ago"`) |
  | `until` | string | No | End time |
  | `repo_path` | string | No | Repository path |
  | `author` | string | No | Author name/email filter |

#### `compare_workspace_checkpoints`
Compares two historical git checkpoints (commit SHAs, branches, or date strings) against each other and current `HEAD`.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `ref1` | string | Yes | First reference (e.g. `"HEAD~1"`, `"1.day.ago"`) |
  | `ref2` | string | Yes | Second reference (e.g. `"HEAD"`, `"main"`) |
  | `repo_path` | string | No | Repository path |
  | `include_diff_content` | boolean | No | Include full unified diff content |

---

### 3. Branch & Merge Safety Tools

#### `conflict_prelim_check`
Performs a dry-run merge check via `git merge-tree` to identify potential merge conflicts before modifying the working directory.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `target_branch` | string | No | Target branch (default: `"main"`) |
  | `source_branch` | string | No | Source branch (default: current branch) |
  | `repo_path` | string | No | Repository path |

#### `detect_stale_branches`
Scans local and remote tracking branches to identify merged or inactive branches eligible for deletion.

- **Annotations:** `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `repo_path` | string | No | Repository path |
  | `days_inactive` | integer | No | Days threshold (default: `30`) |
  | `include_remote` | boolean | No | Check remote tracking branches (default: `true`) |

---

### 4. Safe Operations Tools

#### `safe_git_reset`
Safely resets workspace state with confirmation prompts for hard resets.

- **Annotations:** `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `target` | string | No | Existing branch, tag, or commit (default: `"HEAD"`); values starting with `-` are rejected |
  | `mode` | string | No | Reset mode (`"--hard"`, `"--soft"`, `"--mixed"`) |
  | `repo_path` | string | No | Repository path |
  | `confirmation_id` | string | No | Confirmation token for second round-trip |

#### `safe_git_checkout`
Safely switches branches or checks out commits. Without `force`, Git refuses to overwrite local changes; `force: true` requires the operator opt-in and explicit confirmation.

- **Annotations:** `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `target` | string | Yes | Existing branch, tag, or commit; pathspecs (such as `.`) and values starting with `-` are rejected |
  | `force` | boolean | No | Force checkout flag |
  | `repo_path` | string | No | Repository path |
  | `confirmation_id` | string | No | Confirmation token |

#### `stash_and_isolate`
Stashes uncommitted changes (including untracked files) into a named isolation checkpoint before executing risky commands. **Disabled unless the server operator sets `GIT_TELEMETRY_ENABLE_DESTRUCTIVE=1`**; otherwise it returns an error without running Git.

- **Annotations:** `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false` (it removes changes from the working tree; they remain recoverable with `git stash pop`)
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `repo_path` | string | No | Repository path |
  | `message` | string | No | Custom stash description |
  | `operation` | string | No | Operation name tag |

---

### 5. Commit Generation Tools

#### `generate_smart_commit`
Analyzes staged diffs and infers a Conventional Commits message (`feat`, `fix`, `refactor`, `docs`, `test`, `chore`). Optionally creates the commit.

- **Annotations:** `readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: false`
- **Arguments:**
  | Argument | Type | Required | Description |
  |----------|------|----------|-------------|
  | `repo_path` | string | No | Repository path |
  | `execute` | boolean | No | Create commit if true (default: `false`) |

---

### 6. Resources & Prompts

The server advertises `resources` and `prompts` capabilities during `initialize`.

#### Protocol method scope

Supported request methods are `initialize`, `tools/list`, `tools/call`,
`resources/list`, `resources/read`, `prompts/list`, and `prompts/get`.
`notifications/initialized` is accepted as a notification. Other MCP methods,
including completion, sampling, logging, and resource subscriptions, are not
implemented and receive JSON-RPC `-32601` (`Method not found`). HTTP requests
are stateless; SSE provides only a bounded in-memory response queue.

#### Resources

`resources/list` exposes these stable resources:

| URI | MIME type | Purpose |
|-----|-----------|---------|
| `telemetry://session/current` | `application/json` | Recent activity and current session |
| `telemetry://history/standup` | `application/json` | JSON standup telemetry envelope |
| `git://delta/latest` | `application/json` | JSON telemetry envelope containing latest diff |

Call `resources/read` with the URI. A repository may be selected with the optional
`repo_path` parameter, or with a URI query such as
`telemetry://session/current?repo_path=/workspace/project`. The path must resolve to
an existing Git working tree. Dynamic resource data passes through the privacy
serializer and oversized payloads are returned as bounded, explicitly truncated
previews.

#### Prompts

`prompts/list` and `prompts/get` expose reusable context assembly:

- `review_debug_loop` — active context plus working-tree delta.
- `generate_commit_message_context` — staged-change context for commit wording.
- `handover_notes` — current state plus recent activity for a handoff.

Prompt arguments accept an optional `repo_path`, which is validated as a Git
working tree before telemetry is collected.

---

## 8. Testing & Verification

Run the comprehensive unit and contract test suite using `uv`:

```bash
# Execute unit, privacy, schema, and contract tests
uv run pytest

# Run with verbose output
uv run pytest -v

# Phase 3 warm-path latency gate (builds a 100k-entry synthetic repo)
uv run pytest -m bench -s
```

Automated tests exercise tool input validation, telemetry output envelopes, prompt delimiters, and secret/path redaction. CI also runs Ruff, Mypy, package build, and the pytest suite.
