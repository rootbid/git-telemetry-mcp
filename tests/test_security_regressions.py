"""Regression tests for the security audit findings.

Each test reproduces a confirmed exploit and asserts it no longer works.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
from starlette.requests import Request

from git_telemetry_mcp import server
from git_telemetry_mcp.privacy import scrub_text
from git_telemetry_mcp.process import validate_repo_path


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


async def _call(name: str, arguments: dict) -> dict:
    response = await server._dispatch(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    return response.get("result", response)


def _text(result: dict) -> str:
    return json.dumps(result)


def _data(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])["data"]


# --- Option injection and confirmation bypass -------------------------------


@pytest.mark.asyncio
async def test_reset_preview_cannot_write_files_via_output_option(
    temp_git_repo, tmp_path, destructive_enabled
):
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL\n")
    result = await _call(
        "safe_git_reset",
        {"repo_path": str(temp_git_repo), "target": f"--output={victim}"},
    )
    assert victim.read_text() == "ORIGINAL\n"
    assert not list(tmp_path.glob("victim.txt..*"))
    assert _data(result)["executed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [".", "-f", "--force", "README.md"])
async def test_checkout_cannot_discard_work_without_confirmation(temp_git_repo, target):
    readme = temp_git_repo / "README.md"
    readme.write_text("UNSAVED WORK\n")
    result = await _call(
        "safe_git_checkout", {"repo_path": str(temp_git_repo), "target": target}
    )
    assert readme.read_text() == "UNSAVED WORK\n"
    assert _data(result)["executed"] is False


@pytest.mark.asyncio
async def test_checkout_cannot_read_files_via_pathspec_from_file(
    temp_git_repo, tmp_path
):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET-LINE\n")
    result = await _call(
        "safe_git_checkout",
        {"repo_path": str(temp_git_repo), "target": f"--pathspec-from-file={secret}"},
    )
    assert "TOPSECRET-LINE" not in _text(result)


@pytest.mark.asyncio
async def test_checkout_of_real_branch_still_works(temp_git_repo):
    _git(temp_git_repo, "branch", "feature/x")
    result = await _call(
        "safe_git_checkout", {"repo_path": str(temp_git_repo), "target": "feature/x"}
    )
    assert _data(result)["executed"] is True
    assert _git(temp_git_repo, "branch", "--show-current").strip() == "feature/x"


@pytest.mark.asyncio
async def test_destructive_operations_are_disabled_by_default(
    temp_git_repo, monkeypatch
):
    monkeypatch.delenv("GIT_TELEMETRY_ENABLE_DESTRUCTIVE", raising=False)
    head = _git(temp_git_repo, "rev-parse", "HEAD")
    for name, arguments in (
        ("safe_git_reset", {"target": "HEAD", "mode": "--hard"}),
        ("safe_git_checkout", {"target": "main", "force": True}),
        ("safe_git_reset", {"confirmation_id": "x", "confirm": True}),
    ):
        result = await _call(name, {"repo_path": str(temp_git_repo), **arguments})
        data = _data(result)
        assert data["executed"] is False
        assert "GIT_TELEMETRY_ENABLE_DESTRUCTIVE" in data["error"]
    assert _git(temp_git_repo, "rev-parse", "HEAD") == head


@pytest.mark.asyncio
async def test_stash_and_isolate_requires_destructive_opt_in(
    temp_git_repo, monkeypatch
):
    monkeypatch.delenv("GIT_TELEMETRY_ENABLE_DESTRUCTIVE", raising=False)
    (temp_git_repo / "README.md").write_text("uncommitted\n")
    result = await _call("stash_and_isolate", {"repo_path": str(temp_git_repo)})
    data = _data(result)
    assert data["stashed"] is False
    assert "GIT_TELEMETRY_ENABLE_DESTRUCTIVE" in data["error"]
    assert _git(temp_git_repo, "stash", "list") == ""
    assert (temp_git_repo / "README.md").read_text() == "uncommitted\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("conflict_prelim_check", {"source_branch": "main", "target_branch": "--output=x"}),
        ("compare_workspace_checkpoints", {"ref1": "HEAD", "ref2": "--output=x"}),
    ],
)
async def test_ref_arguments_reject_options(temp_git_repo, name, arguments):
    result = await _call(name, {"repo_path": str(temp_git_repo), **arguments})
    assert "must not start with '-'" in _data(result)["error"]
    assert not (temp_git_repo / "x").exists()


# --- Repository-controlled configuration must not execute commands ----------


@pytest.mark.asyncio
async def test_repo_fsmonitor_does_not_execute(temp_git_repo, tmp_path):
    marker = tmp_path / "fsmonitor-ran"
    _git(temp_git_repo, "config", "core.fsmonitor", f"touch {marker}; false")
    await _call("get_active_context_pack", {"repo_path": str(temp_git_repo)})
    await _call("working_dir_delta", {"repo_path": str(temp_git_repo)})
    assert not marker.exists()


@pytest.mark.asyncio
async def test_repo_filter_and_textconv_drivers_do_not_execute(temp_git_repo, tmp_path):
    marker = tmp_path / "driver-ran"
    (temp_git_repo / ".gitattributes").write_text("README.md filter=evil diff=evil\n")
    for key in ("filter.evil.clean", "filter.evil.smudge", "filter.evil.process"):
        _git(temp_git_repo, "config", key, f"sh -c 'touch {marker}; cat'")
    _git(temp_git_repo, "config", "diff.evil.textconv", f"sh -c 'touch {marker}; cat $0'")
    (temp_git_repo / "README.md").write_text("changed\n")
    for name, arguments in (
        ("working_dir_delta", {"include_diff": True}),
        ("explain_uncommitted_drift", {}),
        ("trace_file_evolution", {"file_path": "README.md"}),
        ("get_active_context_pack", {}),
    ):
        await _call(name, {"repo_path": str(temp_git_repo), **arguments})
    assert not marker.exists()


def _forge_signed_head(repo: Path) -> None:
    """Point HEAD at a commit with a signature header so `git log` verifies it."""
    tree = _git(repo, "rev-parse", "HEAD^{tree}").strip()
    parent = _git(repo, "rev-parse", "HEAD").strip()
    raw = (
        f"tree {tree}\nparent {parent}\n"
        "author A <a@a> 1700000000 +0000\ncommitter A <a@a> 1700000000 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n"
        "\nsigned\n"
    )
    sha = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=raw,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(repo, "update-ref", "HEAD", sha)


@pytest.mark.asyncio
async def test_repo_gpg_program_does_not_execute(temp_git_repo, tmp_path):
    marker = tmp_path / "gpg-ran"
    script = tmp_path / "fake-gpg"
    script.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    script.chmod(0o755)
    _git(temp_git_repo, "config", "gpg.program", str(script))
    _git(temp_git_repo, "config", "log.showSignature", "true")
    _forge_signed_head(temp_git_repo)
    await _call("git_timeline", {"repo_path": str(temp_git_repo), "since": "1000 weeks ago"})
    await _call("get_active_context_pack", {"repo_path": str(temp_git_repo)})
    assert not marker.exists()


@pytest.mark.asyncio
async def test_branch_named_like_override_does_not_disable_hardening(
    temp_git_repo, tmp_path
):
    marker = tmp_path / "hook-ran"
    _git(temp_git_repo, "branch", "core.hooksPath=/dev/null")
    hook = temp_git_repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    await _call(
        "safe_git_checkout",
        {"repo_path": str(temp_git_repo), "target": "core.hooksPath=/dev/null"},
    )
    assert not marker.exists()


# --- Allowed roots ----------------------------------------------------------


@pytest.mark.asyncio
async def test_allowed_roots_cannot_be_escaped_with_gitdir_pointer(
    temp_git_repo, tmp_path, monkeypatch
):
    allowed = tmp_path / "allowed"
    project = allowed / "proj"
    project.mkdir(parents=True)
    (project / ".git").write_text(f"gitdir: {temp_git_repo / '.git'}\n")
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(allowed))
    with pytest.raises(ValueError, match="outside allowed roots"):
        await validate_repo_path(str(project))


@pytest.mark.asyncio
async def test_allowed_roots_still_accept_repos_inside(temp_git_repo, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(temp_git_repo.parent))
    assert await validate_repo_path(str(temp_git_repo)) == str(temp_git_repo.resolve())


# --- Redaction --------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ("X-Api-Key: abc123secret", "abc123secret"),
        ("mysql -u root -pS3cr3tPw db", "S3cr3tPw"),
        ("curl -u admin:hunter2 https://x", "hunter2"),
        ("tool --password hunter2", "hunter2"),
        ("sshpass -p hunter2 ssh host", "hunter2"),
        ("https://" + "a1" * 20 + "@github.com/o/r", "a1" * 20),
        ("https://deploy:pa/ss@host/x", "pa/ss"),
        ('password = "correct horse battery staple"', "battery staple"),
        ("key AIza" + "B" * 35, "B" * 35),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEsecretbody", "MIIEsecretbody"),
    ],
)
def test_redaction_covers_audited_secret_shapes(text, leak):
    assert leak not in scrub_text(text)


@pytest.mark.parametrize(
    "text",
    ["git@github.com:o/r.git", "ssh -p 22 host", "mkdir -p dir", "gcc -pthread x.c"],
)
def test_redaction_leaves_ordinary_text(text):
    assert scrub_text(text) == text


# --- HTTP transport ---------------------------------------------------------


def _request(path, method="GET", headers=None, chunks=(b"",), query=b""):
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8787),
        "scheme": "http",
    }
    pending = list(chunks)

    async def receive():
        if not pending:
            return {"type": "http.disconnect"}
        body = pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    return Request(scope, receive)


@pytest.mark.asyncio
async def test_dns_rebinding_host_is_rejected(monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    for host in ("attacker.example:8787", "attacker.example"):
        response = await server.health(_request("/health", headers={"Host": host}))
        assert response.status_code == 403
        response = await server.mcp_sse(_request("/sse", headers={"Host": host}))
        assert response.status_code == 403
    for host in ("127.0.0.1:8787", "localhost:8787", "[::1]:8787"):
        response = await server.health(_request("/health", headers={"Host": host}))
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_sse_ignores_client_chosen_session_id(monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    victim_queue = object()
    server._sse_sessions["victim-session"] = victim_queue  # type: ignore[assignment]
    before = set(server._sse_sessions)
    try:
        await server.mcp_sse(
            _request(
                "/sse",
                headers={"Mcp-Session-Id": "victim-session"},
                query=b"session_id=victim-session",
            )
        )
        assert server._sse_sessions["victim-session"] is victim_queue
        created = set(server._sse_sessions) - before
        assert len(created) == 1 and "victim-session" not in created
    finally:
        for key in set(server._sse_sessions) - before:
            server._sse_sessions.pop(key, None)
        server._sse_sessions.pop("victim-session", None)


@pytest.mark.asyncio
async def test_chunked_body_is_size_limited_while_streaming(monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("GIT_TELEMETRY_MAX_REQUEST_BYTES", "1024")
    request = _request(
        "/mcp",
        method="POST",
        headers={"Content-Type": "application/json"},  # no Content-Length
        chunks=[b"x" * 600, b"x" * 600, b"x" * 600],
    )
    response = await server.mcp_post(request)
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_deeply_nested_json_is_a_parse_error_not_a_crash(monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    body = b"[" * 200_000 + b"]" * 200_000
    request = _request(
        "/mcp", method="POST", headers={"Content-Type": "application/json"}, chunks=[body]
    )
    response = await server.mcp_post(request)
    assert json.loads(response.body)["error"]["code"] == -32700


@pytest.mark.asyncio
async def test_unknown_names_are_not_echoed_into_headers(monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "evil\r\nX-Injected: 1 ☃", "arguments": {}},
        }
    ).encode()
    request = _request(
        "/mcp", method="POST", headers={"Content-Type": "application/json"}, chunks=[body]
    )
    response = await server.mcp_post(request)
    assert response.status_code == 200
    assert "mcp-name" not in response.headers
    assert "x-injected" not in response.headers


# --- History path probing ---------------------------------------------------


@pytest.mark.asyncio
async def test_history_rejections_do_not_reveal_file_existence(temp_git_repo, tmp_path):
    existing = tmp_path / "exists.txt"
    existing.write_text("x\n")
    errors = set()
    for path in (str(existing), str(tmp_path / "missing.txt"), str(tmp_path), os.devnull):
        result = await _call(
            "dev_activity",
            {
                "repo_path": str(temp_git_repo),
                "since": "1 hour ago",
                "shell_history_path": path,
            },
        )
        errors.add(_data(result)["history_error"])
    assert errors == {"History path is not permitted"}


# --- Concurrency bound -------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_tool_executions_are_bounded(monkeypatch):
    import asyncio

    monkeypatch.setenv("GIT_TELEMETRY_MAX_CONCURRENT_REQUESTS", "2")
    running = 0
    peak = 0

    async def slow_handler(arguments):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return "{}"

    monkeypatch.setitem(
        server.TOOLS_REGISTRY,
        "slow_test_tool",
        {"handler": slow_handler, "definition": {"inputSchema": {"type": "object"}}},
    )
    results = await asyncio.gather(*(_call("slow_test_tool", {}) for _ in range(8)))
    assert all(not result.get("isError") for result in results)
    assert peak == 2


def test_startup_warns_about_unauthenticated_and_destructive_modes(monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("GIT_TELEMETRY_ENABLE_DESTRUCTIVE", raising=False)
    assert [w.split(" ")[0] for w in server._startup_warnings()] == [
        "GIT_TELEMETRY_AUTH_TOKEN"
    ]
    monkeypatch.setenv("GIT_TELEMETRY_AUTH_TOKEN", "t")
    monkeypatch.setenv("GIT_TELEMETRY_ENABLE_DESTRUCTIVE", "1")
    assert [w.split(" ")[0] for w in server._startup_warnings()] == [
        "GIT_TELEMETRY_ENABLE_DESTRUCTIVE"
    ]
