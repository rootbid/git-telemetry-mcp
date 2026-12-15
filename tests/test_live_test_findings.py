"""Regressions for bugs found while recording demos against real clients."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from starlette.requests import Request

from git_telemetry_mcp.porcelain import parse_porcelain_v2
from git_telemetry_mcp.privacy import scrub_text
from git_telemetry_mcp.process import SafeProcessTimeout
from git_telemetry_mcp.server import (
    MCP_PROTOCOL_VERSION,
    _handle_resources_read,
    _handle_tools_call,
    _standup_lines,
    mcp_post,
)
from git_telemetry_mcp.temporal import resolve_time_range
from git_telemetry_mcp.tools import TOOLS_REGISTRY, file_evolution
from git_telemetry_mcp.tools.active_context_pack import get_active_context_pack
from git_telemetry_mcp.tools.conflict_check import conflict_prelim_check
from git_telemetry_mcp.tools.file_evolution import _summarize_incremental_blame
from git_telemetry_mcp.tools.git_timeline import git_timeline
from git_telemetry_mcp.tools.safe_operations import safe_git_reset
from git_telemetry_mcp.tools.working_dir_delta import working_dir_delta


async def _post(body: dict, headers: dict | None = None):
    payload = json.dumps(body).encode()
    headers = {"content-type": "application/json", **(headers or {})}
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8787),
        "scheme": "http",
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    return await mcp_post(Request(scope, receive))


def _initialize(version: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "claude-code", "version": "2.1.340"},
        },
    }


# --- Protocol version negotiation (Claude Code rejected the server) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2025-11-25", "2025-06-18", MCP_PROTOCOL_VERSION])
async def test_initialize_answers_with_a_supported_client_version(version):
    response = await _post(_initialize(version))
    body = json.loads(response.body)
    assert body["result"]["protocolVersion"] == version
    assert response.headers["mcp-protocol-version"] == version


@pytest.mark.asyncio
async def test_initialize_answers_unknown_version_with_latest():
    response = await _post(_initialize("1999-01-01"))
    body = json.loads(response.body)
    assert body["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION


@pytest.mark.asyncio
async def test_later_requests_echo_negotiated_version_header():
    response = await _post(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers={"mcp-protocol-version": "2025-11-25"},
    )
    assert response.headers["mcp-protocol-version"] == "2025-11-25"


# --- Credential-named variables that leaked through dev_activity ---


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("PGPASSWORD=hunter2-prod psql -h db.internal", "hunter2-prod"),
        ("export STRIPE_SECRET_KEY=whsec_abc123def456", "whsec_abc123def456"),
        ("export DJANGO_SECRET_KEY=x8f!2kd9sl", "x8f!2kd9sl"),
        ("export OPENAI_API_KEY=not-a-known-format", "not-a-known-format"),
        ("MYSQL_PWD=s3cret mysql -u root", "s3cret"),
        ('SECRET_KEY="two words"', "two words"),
    ],
)
def test_prefixed_credential_assignments_are_redacted(line, secret):
    assert secret not in scrub_text(line)


@pytest.mark.parametrize(
    "line",
    ["export PWD=/srv/app", "monkey=banana", "passport=123", "bypass=1", "keyboard=us"],
)
def test_lookalike_names_are_not_redacted(line):
    assert scrub_text(line) == line


# --- Standup resource listed each commit two or three times ---


def test_standup_lines_list_each_commit_once():
    sha = "782cb2328831"
    events = [
        {"type": "reflog", "sha": sha, "action": "commit", "message": "commit: Add store"},
        {"type": "reflog", "sha": sha, "action": "commit", "message": "commit: Add store"},
        {"type": "commit", "sha": sha, "message": "Add store"},
        {"type": "branch", "sha": sha, "branch": "feature"},
        {
            "type": "reflog",
            "sha": "53c7e5dd3dc8",
            "action": "checkout",
            "message": "checkout: moving from main to feature",
        },
    ]
    assert _standup_lines(events) == [
        "- commit 782cb23: Add store",
        "- reflog: checkout: moving from main to feature",
    ]


@pytest.fixture
def repo_with_new_commit(temp_git_repo):
    (temp_git_repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(temp_git_repo), "add", "a.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(temp_git_repo), "commit", "-qm", "Add a"], check=True
    )
    return temp_git_repo


@pytest.mark.asyncio
async def test_standup_resource_has_no_duplicate_lines(repo_with_new_commit):
    temp_git_repo = repo_with_new_commit
    result = await _handle_resources_read(
        {"uri": "telemetry://history/standup", "repo_path": str(temp_git_repo)}
    )
    content = json.loads(result["contents"][0]["text"])["data"]["content"]
    lines = [line for line in content.splitlines() if line.startswith("- ")]
    assert lines and len(lines) == len(set(lines))
    assert sum("Add a" in line for line in lines) == 1


# --- Rejected repo_path reported as a generic tool failure ---


@pytest.mark.asyncio
async def test_repo_outside_allowed_roots_names_the_reason(
    temp_git_repo, tmp_path, monkeypatch
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(allowed))
    result = await _handle_tools_call(
        {
            "name": "get_active_context_pack",
            "arguments": {"repo_path": str(temp_git_repo)},
        }
    )
    text = result["content"][0]["text"]
    assert result["isError"] is True
    assert text == "Invalid repo_path: outside GIT_TELEMETRY_ALLOWED_ROOTS"
    assert str(temp_git_repo) not in text


@pytest.mark.asyncio
async def test_non_repository_names_the_reason(tmp_path: Path):
    result = await _handle_tools_call(
        {"name": "get_active_context_pack", "arguments": {"repo_path": str(tmp_path)}}
    )
    assert result["content"][0]["text"] == "Invalid repo_path: not a Git worktree"


# --- Confirmation id was only in structuredContent ---


@pytest.mark.asyncio
async def test_confirmation_text_tells_older_clients_how_to_proceed(
    temp_git_repo, monkeypatch
):
    monkeypatch.setenv("GIT_TELEMETRY_ENABLE_DESTRUCTIVE", "1")
    result = await safe_git_reset(
        {"repo_path": str(temp_git_repo), "target": "HEAD", "mode": "--hard"}
    )
    token = result["inputSchema"]["properties"]["confirmation_id"]["const"]
    text = result["content"][0]["text"]
    assert f'confirmation_id="{token}"' in text
    assert "confirm=true" in text


# --- Second round: edge-case repositories ---

def _git(repo: Path, *args: str, check: bool = True) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True)


def _data(text: str) -> dict:
    return json.loads(text)["data"]


@pytest.mark.parametrize(
    "text",
    [
        "x" * 50_000,  # a long commit message froze the server for over 12 minutes
        "aB3" * 17_000,
        "a." * 25_000,
        "a-" * 25_000,
        "a=" * 25_000,
        "s://" * 12_500,
        "x-" * 25_000,
    ],
)
def test_scrubbing_long_runs_is_linear(text):
    start = time.monotonic()
    scrub_text(text, include_paths=True)
    assert time.monotonic() - start < 2.0


def test_url_credentials_still_redacted_after_regex_bounds():
    out = scrub_text("git clone https://deploy:p/ss@github.com/org/repo")
    assert "p/ss" not in out


def test_porcelain_paths_keep_spaces_and_unicode():
    lines = [
            "# branch.oid abc",
            "1 .M N... 100644 100644 100644 aaa aaa docs/release notes.md",
            "2 R. N... 100644 100644 100644 aaa aaa R100 new name.py\told name.py",
            "u UU N... 100644 100644 100644 100644 aaa bbb ccc conflicted file.c",
            "? données/ünïcödé file.txt",
    ]
    text = "\n".join(lines)
    assert [(e.kind, e.path) for e in parse_porcelain_v2(text)] == [
        ("1", "docs/release notes.md"),
        ("2", "new name.py"),
        ("u", "conflicted file.c"),
        ("?", "données/ünïcödé file.txt"),
    ]


@pytest.fixture
def repo_with_unicode_change(temp_git_repo):
    target = temp_git_repo / "données" / "ünïcödé file.txt"
    target.parent.mkdir()
    target.write_text("one\n")
    _git(temp_git_repo, "add", "-A")
    _git(temp_git_repo, "commit", "-qm", "add file")
    target.write_text("two\n")
    return temp_git_repo


@pytest.mark.asyncio
async def test_modified_files_report_full_unicode_paths(repo_with_unicode_change):
    repo = str(repo_with_unicode_change)
    pack = _data(await get_active_context_pack({"repo_path": repo}))
    delta = _data(await working_dir_delta({"repo_path": repo}))
    assert pack["modified_files"] == ["données/ünïcödé file.txt"]
    assert delta["unstaged"]["files"] == ["données/ünïcödé file.txt"]


@pytest.fixture
def detached_repo(temp_git_repo):
    (temp_git_repo / "b.txt").write_text("b\n")
    _git(temp_git_repo, "add", "b.txt")
    _git(temp_git_repo, "commit", "-qm", "second")
    _git(temp_git_repo, "checkout", "-q", "--detach", "HEAD~1")
    return temp_git_repo


@pytest.mark.asyncio
async def test_detached_head_is_named_in_context_pack(detached_repo):
    data = _data(await get_active_context_pack({"repo_path": str(detached_repo)}))
    assert data["state"]["detached_head"] is True
    assert data["summary"].startswith("On detached HEAD at ")


@pytest.mark.asyncio
async def test_conflict_check_works_from_detached_head(detached_repo):
    data = _data(
        await conflict_prelim_check(
            {"repo_path": str(detached_repo), "target_branch": "main"}
        )
    )
    assert "error" not in data
    assert data["source_branch"] == "HEAD"
    assert data["behind"] == 1


@pytest.fixture
def repo_mid_merge(temp_git_repo):
    readme = temp_git_repo / "README.md"
    _git(temp_git_repo, "checkout", "-qb", "side")
    readme.write_text("side\n")
    _git(temp_git_repo, "commit", "-qam", "side")
    _git(temp_git_repo, "checkout", "-q", "main")
    readme.write_text("main\n")
    _git(temp_git_repo, "commit", "-qam", "main")
    _git(temp_git_repo, "merge", "side", check=False)
    return temp_git_repo


@pytest.mark.asyncio
async def test_working_dir_delta_lists_conflicted_files(repo_mid_merge):
    data = _data(await working_dir_delta({"repo_path": str(repo_mid_merge)}))
    assert data["unmerged"] == ["README.md"]
    assert "1 unmerged" in data["summary"]


@pytest.mark.asyncio
async def test_unparseable_time_range_is_flagged(temp_git_repo):
    data = _data(await git_timeline({"repo_path": str(temp_git_repo), "since": "banana"}))
    assert "Could not interpret 'banana'" in data["range"]["warning"]


@pytest.mark.asyncio
async def test_parsed_time_range_has_no_warning(temp_git_repo):
    data = _data(
        await git_timeline({"repo_path": str(temp_git_repo), "since": "2.hours.ago"})
    )
    assert "warning" not in data["range"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", ["today", "yesterday", "this week", "last week"])
async def test_calendar_phrases_resolve(phrase, temp_git_repo):
    resolved = await resolve_time_range(phrase, repo_path=str(temp_git_repo))
    assert resolved["resolved_from"] == "calendar"
    assert resolved["since"] < resolved["until"]


def test_stash_tool_says_it_stashes_immediately():
    definition = TOOLS_REGISTRY["stash_and_isolate"]["definition"]
    assert definition["description"].startswith("Immediately stashes")
    assert "Not a subcommand" in definition["inputSchema"]["properties"]["operation"]["description"]


# --- Third round: the Linux kernel repository ---


def _commit_as(repo: Path, author: str, path: str, text: str) -> None:
    (repo / path).write_text(text)
    _git(repo, "add", path)
    _git(repo, "-c", f"user.name={author}", "commit", "-qm", f"edit by {author}")


@pytest.fixture
def repo_with_long_file(temp_git_repo):
    _commit_as(temp_git_repo, "Ada", "big.c", "".join(f"line {i}\n" for i in range(200)))
    lines = (temp_git_repo / "big.c").read_text().splitlines(keepends=True)
    lines[150:] = [f"rewritten {i}\n" for i in range(150, 200)]
    _commit_as(temp_git_repo, "Grace", "big.c", "".join(lines))
    return temp_git_repo


@pytest.mark.asyncio
async def test_blame_summary_counts_whole_file_under_small_output_budget(
    repo_with_long_file, monkeypatch
):
    # --line-porcelain output for 200 lines is far above this budget, so the
    # old parser counted only the start of the file.
    monkeypatch.setenv("GIT_TELEMETRY_MAX_OUTPUT_BYTES", "4000")
    data = _data(
        await TOOLS_REGISTRY["trace_file_evolution"]["handler"](
            {"repo_path": str(repo_with_long_file), "file_path": "big.c"}
        )
    )
    assert data["blame_summary"] == {"Ada": 150, "Grace": 50}
    assert "blame_note" not in data


def test_incremental_blame_parser():
    sha_a, sha_b = "a" * 40, "b" * 40
    text = "\n".join(
        [
            f"{sha_a} 1 1 3",
            "author Ada",
            "filename big.c",
            f"{sha_b} 4 4 2",
            "author Grace",
            "filename big.c",
            f"{sha_a} 6 6 5",
            "filename big.c",
        ]
    )
    assert _summarize_incremental_blame(text) == {"Ada": 8, "Grace": 2}


class _SlowBlame:
    returncode = None
    truncated = False

    async def communicate(self):
        raise SafeProcessTimeout("subprocess timed out after 15s")


@pytest.mark.asyncio
async def test_blame_timeout_keeps_commit_history(temp_git_repo, monkeypatch):
    real_exec = file_evolution.asyncio.create_subprocess_exec

    async def fake_exec(*command, **kwargs):
        if "blame" in command:
            return _SlowBlame()
        return await real_exec(*command, **kwargs)

    monkeypatch.setattr(file_evolution.asyncio, "create_subprocess_exec", fake_exec)
    data = _data(
        await file_evolution.trace_file_evolution(
            {"repo_path": str(temp_git_repo), "file_path": "README.md"}
        )
    )
    assert data["commit_history"]
    assert data["blame_summary"] == {}
    assert "time limit" in data["blame_note"]


@pytest.mark.asyncio
async def test_git_timeout_reports_a_clear_error(monkeypatch, temp_git_repo):
    async def slow_tool(arguments):
        raise SafeProcessTimeout("subprocess timed out after 15s")

    monkeypatch.setitem(TOOLS_REGISTRY["git_timeline"], "handler", slow_tool)
    result = await _handle_tools_call(
        {"name": "git_timeline", "arguments": {"since": "1.day.ago"}}
    )
    assert result["isError"] is True
    assert "GIT_TELEMETRY_GIT_TIMEOUT_SECONDS" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_tag_names_anchor_time_ranges(temp_git_repo):
    _git(temp_git_repo, "tag", "v1.0")
    resolved = await resolve_time_range("v1.0", repo_path=str(temp_git_repo))
    assert resolved["resolved_from"] == "git_ref"
    assert "warning" not in resolved


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["--all", "main..HEAD", "HEAD@{1}", "a b"])
async def test_option_or_range_shaped_refs_are_not_anchors(text, temp_git_repo):
    resolved = await resolve_time_range(text, repo_path=str(temp_git_repo))
    assert resolved["resolved_from"] != "git_ref"


# --- Fourth round: Claude Code calling the tools on its own ---


@pytest.mark.asyncio
async def test_unknown_arguments_name_the_expected_ones():
    # Claude Code guessed base/head for conflict_prelim_check.
    result = await _handle_tools_call(
        {
            "name": "conflict_prelim_check",
            "arguments": {"base": "main", "head": "feature"},
        }
    )
    text = result["content"][0]["text"]
    assert result["isError"] is True
    assert "unknown argument 'base', 'head'" in text
    assert "target_branch" in text and "source_branch" in text


@pytest.mark.asyncio
async def test_missing_and_enum_arguments_are_named_without_values():
    missing = await _handle_tools_call({"name": "dev_activity", "arguments": {}})
    assert "missing required argument 'since'" in missing["content"][0]["text"]
    bad_mode = await _handle_tools_call(
        {"name": "safe_git_reset", "arguments": {"mode": "hard-secret-value"}}
    )
    text = bad_mode["content"][0]["text"]
    assert "argument 'mode' must be one of: --hard, --soft, --mixed" in text
    assert "hard-secret-value" not in text


@pytest.mark.asyncio
async def test_unsafe_argument_names_are_not_echoed():
    result = await _handle_tools_call(
        {"name": "git_timeline", "arguments": {"since": "1.day.ago", "x\r\nInjected: 1": 1}}
    )
    text = result["content"][0]["text"]
    assert "Injected" not in text
    assert "unknown argument an unrecognised name" in text


@pytest.mark.asyncio
async def test_missing_repo_path_tells_the_caller_to_send_one(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)  # the server runs outside any repository
    result = await _handle_tools_call({"name": "get_active_context_pack", "arguments": {}})
    text = result["content"][0]["text"]
    assert text.startswith("Invalid repo_path: repo_path was not given")
    assert "absolute path" in text


# --- Review findings on this branch ---


@pytest.fixture
def repo_with_latin1_name(temp_git_repo):
    path = os.fsencode(temp_git_repo) + b"/caf\xe9.txt"
    with open(path, "wb") as fh:
        fh.write(b"one\n")
    _git(temp_git_repo, "add", "-A")
    _git(temp_git_repo, "commit", "-qm", "latin-1 name")
    with open(path, "wb") as fh:
        fh.write(b"two\n")
    return temp_git_repo


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", ["working_dir_delta", "explain_uncommitted_drift", "get_active_context_pack"]
)
async def test_non_utf8_file_names_do_not_break_tools(tool, repo_with_latin1_name):
    result = await _handle_tools_call(
        {"name": tool, "arguments": {"repo_path": str(repo_with_latin1_name)}}
    )
    assert not result.get("isError"), result


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/etc/passwd", "/etc/does-not-exist", "/etc"])
async def test_outside_roots_hides_whether_a_path_exists(path, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(tmp_path))
    result = await _handle_tools_call(
        {"name": "get_active_context_pack", "arguments": {"repo_path": path}}
    )
    assert result["content"][0]["text"] == (
        "Invalid repo_path: outside GIT_TELEMETRY_ALLOWED_ROOTS"
    )


@pytest.mark.parametrize(
    "line",
    [
        "42https://deploy:hunter2@host",
        "-https://user:hunter2@host/x",
        "..https://user:hunter2@host",
        "https://oauth2:" + "A" * 600 + "@gitlab.com/x",
    ],
)
def test_url_credentials_in_awkward_positions_are_redacted(line):
    out = scrub_text(line)
    assert "hunter2" not in out and "A" * 600 not in out


@pytest.mark.asyncio
async def test_working_dir_delta_accepts_exclude_patterns(temp_git_repo):
    (temp_git_repo / "README.md").write_text("changed\n")
    (temp_git_repo / "other.txt").write_text("x\n")
    _git(temp_git_repo, "add", "other.txt")
    _git(temp_git_repo, "commit", "-qm", "other")
    (temp_git_repo / "other.txt").write_text("y\n")
    result = await _handle_tools_call(
        {
            "name": "working_dir_delta",
            "arguments": {
                "repo_path": str(temp_git_repo),
                "include_diff": True,
                "exclude_patterns": ["other.txt", "*.log"],
            },
        }
    )
    assert not result.get("isError"), result
    diff = json.dumps(result["structuredContent"])
    assert "README.md" in diff and "+y" not in diff


@pytest.mark.asyncio
async def test_secret_or_multiline_argument_names_are_not_echoed():
    token = "ghp_" + "a" * 36
    result = await _handle_tools_call(
        {"name": "git_timeline", "arguments": {"since": "1.day.ago", token: 1, "x\n": 1}}
    )
    text = result["content"][0]["text"]
    assert token not in text and "x\n" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["v1..main", "v1...main"])
async def test_revision_ranges_are_not_time_anchors(text, temp_git_repo):
    _git(temp_git_repo, "tag", "v1")
    resolved = await resolve_time_range(text, repo_path=str(temp_git_repo))
    assert resolved["resolved_from"] != "git_ref"
