"""Phase 3: incremental, in-memory shell-history index for dev_activity."""

import importlib
import json
import os
import time
from pathlib import Path

import pytest

from git_telemetry_mcp.index import history
from git_telemetry_mcp.index.history import history_commands
from git_telemetry_mcp.tools.dev_activity import (
    _parse_bash_history,
    _parse_zsh_history,
    _read_history,
    dev_activity,
)

NOW = 1_797_000_000
dev_activity_module = importlib.import_module("git_telemetry_mcp.tools.dev_activity")


@pytest.fixture(autouse=True)
def _fresh_history_cache():
    history.reset()
    yield
    history.reset()


def zsh_lines(start: int, count: int, step: int = 30) -> str:
    return "".join(f": {start + i * step}:0;cmd-{i} --flag\n" for i in range(count))


def bash_lines(start: int, count: int, step: int = 30) -> str:
    return "".join(f"#{start + i * step}\ncmd-{i} --flag\n" for i in range(count))


def oracle(path: Path, since: float, until: float) -> list[dict]:
    lines, _ = _read_history(path)
    parse = _parse_zsh_history if path.name == ".zsh_history" else _parse_bash_history
    return parse(lines, since, until)


@pytest.mark.parametrize(("name", "writer"), [(".zsh_history", zsh_lines), (".bash_history", bash_lines)])
def test_history_parity(tmp_path, name, writer):
    path = tmp_path / name
    path.write_text(writer(NOW, 400))
    since, until = NOW + 3000, NOW + 6000
    result = history_commands(path, since, until)
    expected = oracle(path, since, until)
    assert result.total == len(expected) > 50
    assert result.commands == expected[-50:]
    assert result.truncated is False


def test_history_incremental_append(tmp_path):
    path = tmp_path / ".zsh_history"
    path.write_text(zsh_lines(NOW, 100))
    history_commands(path, NOW, NOW + 10**6)
    with path.open("a") as handle:
        handle.write(f": {NOW + 99999}:0;appended-command\n")
    result = history_commands(path, NOW, NOW + 10**6)
    assert result.commands[-1]["command"] == "appended-command"
    assert history.last_ingest_lines() == 1


def test_bash_timestamp_split_across_appends(tmp_path):
    path = tmp_path / ".bash_history"
    path.write_text(bash_lines(NOW, 3) + f"#{NOW + 500}\n")
    history_commands(path, NOW, NOW + 10**6)
    with path.open("a") as handle:
        handle.write("late-command\n")
    result = history_commands(path, NOW, NOW + 10**6)
    assert result.commands[-1] == {
        "timestamp": "2026-12-11T14:48:20+00:00",
        "command": "late-command",
    }


def test_history_rewrite_reingests(tmp_path):
    path = tmp_path / ".bash_history"
    path.write_text(bash_lines(NOW, 50))
    history_commands(path, NOW, NOW + 10**6)
    # bash without histappend rewrites the whole file on exit.
    path.write_text(bash_lines(NOW + 10_000, 5))
    result = history_commands(path, NOW, NOW + 10**6)
    assert result.total == 5


def test_recent_commands_survive_large_file(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_MAX_HISTORY_BYTES", "4096")
    path = tmp_path / ".zsh_history"
    path.write_text(zsh_lines(NOW, 2000) + f": {NOW + 10**6}:0;newest\n")
    result = history_commands(path, NOW, NOW + 2 * 10**6)
    assert result.commands[-1]["command"] == "newest"
    assert result.truncated is True
    assert result.total == len(oracle(path, NOW, NOW + 2 * 10**6))


def test_bash_without_timestamps_reports_it(tmp_path):
    path = tmp_path / ".bash_history"
    path.write_text("ls\npwd\n")
    result = history_commands(path, 0, NOW)
    assert result.total == 0 and result.has_timestamps is False


def test_history_secrets_scrubbed_and_not_persisted(tmp_path):
    secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
    path = tmp_path / ".zsh_history"
    path.write_text(f": {NOW}:0;export AWS_SECRET_ACCESS_KEY={secret}\n")
    result = history_commands(path, NOW - 1, NOW + 1)
    assert secret not in json.dumps(result.commands)
    index_dir = Path(os.environ["GIT_TELEMETRY_INDEX_DIR"])
    assert not any(index_dir.rglob("*history*"))


async def test_dev_activity_reads_history_once(temp_git_repo, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    path = allowed / ".zsh_history"
    now = int(time.time())
    path.write_text(f": {now - 30}:0;recent-command\n")
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_HISTORY_ROOTS", str(allowed))
    args = {"since": "1.hour.ago", "repo_path": str(temp_git_repo), "shell_history_path": str(path)}
    first = json.loads(await dev_activity(args))

    def must_not_reparse(*_a, **_k):
        raise AssertionError("history re-read from scratch")

    monkeypatch.setattr(dev_activity_module, "_read_history", must_not_reparse)
    second = json.loads(await dev_activity(args))
    assert second["data"]["shell_commands"] == first["data"]["shell_commands"]
    assert first["data"]["shell_commands"][0]["command"] == "recent-command"


async def test_dev_activity_without_index_matches(temp_git_repo, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    path = allowed / ".bash_history"
    now = int(time.time())
    path.write_text(bash_lines(now - 3000, 80))
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_HISTORY_ROOTS", str(allowed))
    args = {"since": "2000-01-01T00:00:00Z", "until": "2099-01-01T00:00:00Z",
            "repo_path": str(temp_git_repo), "shell_history_path": str(path)}
    with_index = json.loads(await dev_activity(args))
    monkeypatch.setenv("GIT_TELEMETRY_INDEX", "0")
    without = json.loads(await dev_activity(args))
    assert with_index == without
