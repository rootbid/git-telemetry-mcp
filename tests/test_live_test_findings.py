"""Regressions for bugs found while recording demos against real clients."""

import json
import subprocess
from pathlib import Path

import pytest
from starlette.requests import Request

from git_telemetry_mcp.privacy import scrub_text
from git_telemetry_mcp.server import (
    MCP_PROTOCOL_VERSION,
    _handle_resources_read,
    _handle_tools_call,
    _standup_lines,
    mcp_post,
)
from git_telemetry_mcp.tools.safe_operations import safe_git_reset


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
