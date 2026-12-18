"""Phase 3: the index answers exactly what the subprocess provider answers."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from git_telemetry_mcp.index import registry
from git_telemetry_mcp.index.registry import provider_for
from git_telemetry_mcp.temporal import GitTemporalProvider, resolve_time_range
from git_telemetry_mcp.tools.git_timeline import git_timeline
from git_telemetry_mcp.tools.session_timeline import get_session_timeline

FAR_PAST = datetime(1970, 1, 2, tzinfo=UTC)
FAR_FUTURE = datetime(2100, 1, 1, tzinfo=UTC)
WIDE = {"since": "2000-01-01T00:00:00Z", "until": "2099-01-01T00:00:00Z"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_EDITOR": "true"},
    ).stdout


def canonical(events: list[dict]) -> list[tuple]:
    keys = ("type", "timestamp", "anchor", "sha", "message", "action", "selector", "author", "branch")
    return sorted(tuple(str(e.get(k)) for k in keys) for e in events)


def _canonical_payload(serialized: str) -> dict:
    payload = json.loads(serialized)
    data = payload["data"]
    data.pop("_meta", None)
    for value in data.values():
        if isinstance(value, list):
            value.sort(key=lambda item: json.dumps(item, sort_keys=True))
    return payload


@pytest.fixture
def scripted_repo(repo_with_history: Path) -> Path:
    repo = repo_with_history
    git(repo, "commit", "-qam", "readme tweak")
    git(repo, "merge", "-q", "--no-ff", "feature/test", "-m", "merge feature")
    git(repo, "checkout", "-qb", "topic")
    (repo / "t.txt").write_text("t\n")
    git(repo, "add", "t.txt")
    git(repo, "commit", "-qm", "topic work")
    git(repo, "commit", "-q", "--amend", "-m", "topic work (amended)")
    git(repo, "rebase", "-q", "main")
    git(repo, "stash", "pop", "-q")
    git(repo, "stash", "push", "-qm", "second stash")
    git(repo, "checkout", "-q", "main")
    return repo


async def _indexed(repo: Path):
    provider = await provider_for(str(repo))
    assert provider.index_state in {"cold", "warm"}
    return provider


async def test_parity_events(scripted_repo):
    indexed = await _indexed(scripted_repo)
    events, truncated = await indexed.events_between(FAR_PAST, FAR_FUTURE)
    assert truncated is False
    oracle = await GitTemporalProvider(str(scripted_repo)).events()
    assert len(oracle) > 20
    assert canonical(events) == canonical(oracle)


@pytest.mark.parametrize("tool", [git_timeline, get_session_timeline])
async def test_parity_tool_payload(scripted_repo, monkeypatch, tool):
    args = {**WIDE, "repo_path": str(scripted_repo)}
    with_index = await tool(args)
    assert json.loads(with_index)["data"]["_meta"]["index"] in {"cold", "warm"}
    monkeypatch.setenv("GIT_TELEMETRY_INDEX", "0")
    without = await tool(args)
    assert json.loads(without)["data"]["_meta"]["index"] == "disabled"
    assert _canonical_payload(with_index) == _canonical_payload(without)


async def test_cold_and_warm_payloads_are_identical(scripted_repo):
    args = {**WIDE, "repo_path": str(scripted_repo)}
    first = json.loads(await git_timeline(args))
    second = json.loads(await git_timeline(args))
    assert second["data"].pop("_meta")["index"] == "warm"
    first["data"].pop("_meta")
    assert first == second


@pytest.mark.parametrize("expr", ["1 checkout ago", "2 checkouts ago", "1 commit ago", "2 commits ago", "1 merge ago"])
async def test_parity_ordinal(scripted_repo, monkeypatch, expr):
    with_index = await resolve_time_range(expr, repo_path=str(scripted_repo))
    monkeypatch.setenv("GIT_TELEMETRY_INDEX", "0")
    registry.reset()
    without = await resolve_time_range(expr, repo_path=str(scripted_repo))
    assert with_index["resolved_from"] != "reflog_ordinal_unresolved"
    assert {k: with_index[k] for k in ("since", "resolved_from", "anchor")} == {
        k: without[k] for k in ("since", "resolved_from", "anchor")
    }


async def test_worktree_parity(repo_with_history, tmp_path):
    wt = tmp_path / "wt"
    git(repo_with_history, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    git(wt, "commit", "-q", "--allow-empty", "-m", "in worktree")
    for path in (repo_with_history, wt):
        indexed = await _indexed(path)
        events, _ = await indexed.events_between(FAR_PAST, FAR_FUTURE)
        oracle = await GitTemporalProvider(str(path)).events()
        assert canonical(events) == canonical(oracle), path


def _git_version() -> tuple[int, int]:
    out = subprocess.run(["git", "version"], capture_output=True, text=True, check=True).stdout
    major, minor = out.split()[2].split(".")[:2]
    return int(major), int(minor)


@pytest.mark.skipif(_git_version() < (2, 45), reason="reftable needs git >= 2.45")
async def test_reftable_falls_back(tmp_path):
    repo = tmp_path / "rt"
    git(tmp_path, "init", "-q", "--ref-format=reftable", str(repo))
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "x")
    provider = await provider_for(str(repo))
    assert provider.index_state == "unavailable"
    payload = json.loads(await git_timeline({**WIDE, "repo_path": str(repo)}))
    assert payload["data"]["_meta"]["index"] == "unavailable"


async def test_non_repo_path_falls_back(tmp_path):
    provider = await provider_for(str(tmp_path))
    assert provider.index_state == "unavailable"


async def test_index_disabled_by_env(repo_with_history, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_INDEX", "0")
    provider = await provider_for(str(repo_with_history))
    assert provider.index_state == "disabled"


async def test_sync_failure_falls_back(repo_with_history, monkeypatch):
    from git_telemetry_mcp.index import sync as sync_module

    async def broken(*_args, **_kwargs):
        raise OSError("disk on fire")

    monkeypatch.setattr(sync_module, "sync", broken)
    monkeypatch.setattr(registry, "sync", broken)
    provider = await provider_for(str(repo_with_history))
    assert provider.index_state == "unavailable"
    payload = json.loads(await git_timeline({**WIDE, "repo_path": str(repo_with_history)}))
    assert payload["data"]["reflog"]


async def test_window_older_than_newest_10k_is_served(tmp_path, monkeypatch):
    from bench.synthetic_repo import build_synthetic_repo

    end = datetime(2026, 6, 1, tzinfo=UTC).timestamp()
    repo = build_synthetic_repo(tmp_path, reflog_entries=30_000, commits=200, span_days=300, end=end)
    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(tmp_path))
    # The first 10 days hold ~1,000 entries, all older than the newest 10k.
    window = {"since": "2025-08-05T00:00:00Z", "until": "2025-08-15T00:00:00Z", "repo_path": str(repo)}
    payload = json.loads(await git_timeline(window))
    assert len(payload["data"]["reflog"]) > 500
    assert payload["data"]["_meta"]["truncated"] is False


async def test_registry_evicts_least_recent_repo(tmp_path, monkeypatch, temp_git_repo):
    monkeypatch.setenv("GIT_TELEMETRY_INDEX_MAX_REPOS", "1")
    other = tmp_path / "other"
    shutil.copytree(temp_git_repo, other)
    await provider_for(str(temp_git_repo))
    await provider_for(str(other))
    assert registry.health()["repos"] == 1
