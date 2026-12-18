"""Regression tests for the Phase 3 whole-branch review findings."""

import asyncio
import json
import os
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from git_telemetry_mcp.index import registry
from git_telemetry_mcp.index import sync as sync_module
from git_telemetry_mcp.index.reflog_files import read_appended
from git_telemetry_mcp.index.registry import index_path, provider_for
from git_telemetry_mcp.index.sync import discover_layout
from git_telemetry_mcp.index.watcher import RepoWatcher
from git_telemetry_mcp.process import CommandResult
from git_telemetry_mcp.temporal import GitTemporalProvider
from git_telemetry_mcp.tools.git_timeline import git_timeline

FAR_PAST = datetime(1970, 1, 2, tzinfo=UTC)
FAR_FUTURE = datetime(2100, 1, 1, tzinfo=UTC)
WIDE = {"since": "2000-01-01T00:00:00Z", "until": "2099-01-01T00:00:00Z"}


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def canonical(events: list[dict]) -> list[tuple]:
    keys = ("type", "timestamp", "anchor", "sha", "message", "action", "selector", "author", "branch")
    return sorted(tuple(str(e.get(k)) for k in keys) for e in events)


async def eventually(predicate, timeout: float = 8.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


async def assert_index_matches_git(repo: Path) -> None:
    provider = await provider_for(str(repo))
    assert provider.index_state in {"cold", "warm"}
    events, _ = await provider.events_between(FAR_PAST, FAR_FUTURE)
    oracle = await GitTemporalProvider(str(repo)).events()
    assert canonical(events) == canonical(oracle)


# --- C1: a failing git call must not wipe commits/branches -------------------


async def test_git_failure_does_not_wipe_commits(repo_with_history, monkeypatch):
    await assert_index_matches_git(repo_with_history)
    git(repo_with_history, "commit", "-q", "--allow-empty", "-m", "while git is sick")
    real_run_git = sync_module.run_git

    async def sick_run_git(repo_path, args, **kwargs):
        if args and args[0] in {"rev-list", "for-each-ref", "log"}:
            return CommandResult(-9, b"", b"subprocess timed out")
        return await real_run_git(repo_path, args, **kwargs)

    monkeypatch.setattr(sync_module, "run_git", sick_run_git)
    provider = await provider_for(str(repo_with_history))
    assert provider.index_state == "unavailable"
    payload = json.loads(await git_timeline({**WIDE, "repo_path": str(repo_with_history)}))
    assert payload["data"]["commits"]

    monkeypatch.setattr(sync_module, "run_git", real_run_git)
    await assert_index_matches_git(repo_with_history)


# --- C2 / I1: watcher coverage and freshness ----------------------------------


@pytest.fixture
def watchers_on():
    registry.enable_watchers(True)
    yield
    registry.enable_watchers(False)


async def test_watcher_sees_worktree_added_after_start(repo_with_history, tmp_path):
    layout = await discover_layout(str(repo_with_history))
    watcher = RepoWatcher(layout)
    watcher.start()
    try:
        await eventually(lambda: watcher.ready)
        wt = tmp_path / "late-wt"
        await asyncio.to_thread(git, repo_with_history, "worktree", "add", "-q", str(wt), "-b", "late")
        await asyncio.sleep(1.0)
        watcher.mark_synced(watcher.generation())
        assert watcher.clean()
        await asyncio.to_thread(git, wt, "checkout", "-q", "--detach")
        await eventually(lambda: not watcher.clean())
    finally:
        await watcher.close()


async def test_watcher_sees_logs_dir_created_after_start(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    layout = await discover_layout(str(repo))
    watcher = RepoWatcher(layout)
    watcher.start()
    try:
        await eventually(lambda: watcher.ready)
        await asyncio.to_thread(
            git, repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "first"
        )
        await asyncio.sleep(1.0)
        watcher.mark_synced(watcher.generation())
        assert watcher.clean()
        await asyncio.to_thread(
            git, repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "second"
        )
        await eventually(lambda: not watcher.clean())
    finally:
        await watcher.close()


async def test_query_right_after_commit_is_fresh(repo_with_history, watchers_on):
    for _ in range(160):
        await provider_for(str(repo_with_history))
        entry = registry._entry_for_path(str(repo_with_history))
        if entry and entry.watcher and entry.watcher.clean():
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("watcher never became clean")
    git(repo_with_history, "commit", "-q", "--allow-empty", "-m", "just now")  # no await: same tick
    provider = await provider_for(str(repo_with_history))
    events, _ = await provider.events_between(FAR_PAST, FAR_FUTURE)
    assert any(e.get("message") == "just now" for e in events if e["type"] == "commit")


# --- I2: interior corruption --------------------------------------------------


END = datetime(2024, 1, 1, tzinfo=UTC).timestamp()


@pytest.fixture
def busy_repo(tmp_path, monkeypatch) -> Path:
    from bench.synthetic_repo import build_synthetic_repo

    monkeypatch.setenv("GIT_TELEMETRY_ALLOWED_ROOTS", str(tmp_path))
    # 1,500 HEAD reflog lines + 400 commits + 1 branch over 100 days.
    return build_synthetic_repo(
        tmp_path, reflog_entries=1500, commits=400, branches=1, span_days=100, end=END
    )


def _corrupt_tail(repo: Path) -> Path:
    path = index_path(Path(subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-dir"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()))
    with sqlite3.connect(path) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    size = path.stat().st_size
    with path.open("r+b") as handle:
        handle.seek(size * 3 // 4)
        handle.write(b"\xa5" * (size - size * 3 // 4))
    return path


async def test_interior_corruption_never_fails_a_tool_and_rebuilds(busy_repo):
    args = {**WIDE, "repo_path": str(busy_repo)}
    expected = json.loads(await git_timeline(args))["data"]
    await registry.close_all()
    _corrupt_tail(busy_repo)
    registry.reset()
    first = json.loads(await git_timeline(args))["data"]  # must not raise
    second = json.loads(await git_timeline(args))["data"]
    third = json.loads(await git_timeline(args))["data"]
    for data in (first, second, third):
        meta = data.pop("_meta")
        assert data["summary"] == expected["summary"], meta
    assert meta["index"] == "warm"


# --- I3: concurrent first requests --------------------------------------------


async def test_parallel_first_requests_start_one_watcher(repo_with_history, watchers_on, monkeypatch):
    starts: list[RepoWatcher] = []
    real_start = RepoWatcher.start

    def counting_start(self):
        starts.append(self)
        real_start(self)

    monkeypatch.setattr(RepoWatcher, "start", counting_start)
    await asyncio.gather(*(provider_for(str(repo_with_history)) for _ in range(5)))
    assert len(starts) == 1
    await registry.close_all()
    assert all(not watcher.healthy for watcher in starts)


# --- I4: trimming above MAX_EVENTS ------------------------------------------


async def test_trim_keeps_commits_and_reports_trimmed_windows(busy_repo, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_INDEX_MAX_EVENTS", "1000")
    await provider_for(str(busy_repo))
    git(busy_repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "next")
    await provider_for(str(busy_repo))
    report = registry.last_report(str(busy_repo))
    assert report.commits_full_reload is False and report.commits_added == 1

    # The first day of history: its reflog lines are the ones trimmed.
    oldest = {"since": "2023-09-23T00:00:00Z", "until": "2023-09-24T00:00:00Z", "repo_path": str(busy_repo)}
    data = json.loads(await git_timeline(oldest))["data"]
    assert data["commits"], "commits are never trimmed"
    assert data["_meta"]["truncated"] is True, "trimmed reflog range must be reported"


# --- I5: in-place truncation then regrowth beyond 4 KB ------------------------


def test_in_place_tail_rewrite_detected_on_large_file(tmp_path):
    path = tmp_path / "HEAD"
    lines = [f"line {i:05d} {'x' * 60}\n".encode() for i in range(200)]
    path.write_bytes(b"".join(lines))
    _, state, _ = read_appended(path, None, key="HEAD")
    inode = path.stat().st_ino
    with path.open("r+b") as handle:  # same inode: truncate the tail, then regrow
        handle.truncate(len(b"".join(lines[:150])))
        handle.seek(0, os.SEEK_END)
        handle.write(b"".join(f"new {i:05d} {'y' * 80}\n".encode() for i in range(80)))
    assert path.stat().st_ino == inode and path.stat().st_size > state.offset
    lines_read, _, rewritten = read_appended(path, state, key="HEAD")
    assert rewritten is True
    assert lines_read[0].startswith(b"line 00000")


# --- security audit findings -------------------------------------------------

PROBE = r"""
import asyncio, json, resource, sys, time
from git_telemetry_mcp.index import registry

async def main(repo):
    started = time.perf_counter()
    provider = await registry.provider_for(repo)
    events, _ = await provider.events_between(
        __import__("datetime").datetime(1970, 1, 2, tzinfo=__import__("datetime").UTC),
        __import__("datetime").datetime(2100, 1, 1, tzinfo=__import__("datetime").UTC),
    )
    print(json.dumps({
        "state": provider.index_state,
        "events": len(events),
        "elapsed": time.perf_counter() - started,
        "maxrss_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
    }))

asyncio.run(main(sys.argv[1]))
"""


def probe(repo: Path, timeout: float = 40.0, **env: str) -> dict:
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [os.sys.executable, "-c", PROBE, str(repo)],
        cwd=project, env={**os.environ, **env}, capture_output=True, text=True, timeout=timeout, check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _make_repo(path: Path, messages=("one", "two")) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    for message in messages:
        git(path, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", message)
    return path


async def test_symlinked_logs_dir_is_not_followed(tmp_path):
    outside = _make_repo(tmp_path / "outside", ("PRIVATE-OUTSIDE-ROOTS commit",))
    git(outside, "checkout", "-q", "-b", "secret-branch-outside")
    hostile = _make_repo(tmp_path / "roots" / "hostile")
    shutil_rmtree = __import__("shutil").rmtree
    shutil_rmtree(hostile / ".git" / "logs")
    (hostile / ".git" / "logs").symlink_to(outside / ".git" / "logs")
    provider = await provider_for(str(hostile))
    events, _ = await provider.events_between(FAR_PAST, FAR_FUTURE)
    leaked = [e for e in events if "PRIVATE-OUTSIDE" in json.dumps(e) or "secret-branch-outside" in json.dumps(e)]
    assert not leaked


async def test_symlinked_logs_refs_dir_is_not_followed(tmp_path):
    outside = _make_repo(tmp_path / "outside2", ("PRIVATE-REFS-LOG",))
    git(outside, "checkout", "-q", "-b", "outside-only")
    hostile = _make_repo(tmp_path / "hostile2")
    shutil_rmtree = __import__("shutil").rmtree
    shutil_rmtree(hostile / ".git" / "logs" / "refs")
    (hostile / ".git" / "logs" / "refs").symlink_to(outside / ".git" / "logs" / "refs")
    provider = await provider_for(str(hostile))
    events, _ = await provider.events_between(FAR_PAST, FAR_FUTURE)
    assert not [e for e in events if "outside-only" in json.dumps(e)]


def test_packed_refs_symlinked_to_dev_zero_is_bounded(tmp_path):
    repo = _make_repo(tmp_path / "r")
    (repo / ".git" / "packed-refs").symlink_to("/dev/zero")
    result = probe(repo)
    assert result["maxrss_mb"] < 250, result
    assert result["elapsed"] < 20, result


def test_packed_refs_fifo_does_not_hang(tmp_path):
    repo = _make_repo(tmp_path / "r")
    packed = repo / ".git" / "packed-refs"
    os.mkfifo(packed)
    # git itself blocks on a FIFO packed-refs, so each git call costs its own
    # timeout (as it does with the index disabled). The index must add no
    # unbounded wait of its own and must fall back to git.
    result = probe(repo, timeout=90.0, GIT_TELEMETRY_GIT_TIMEOUT_SECONDS="2")
    assert result["state"] == "unavailable", result
    assert result["elapsed"] < 15, result


def test_huge_sparse_reflog_is_bounded(tmp_path):
    repo = _make_repo(tmp_path / "r")
    log = repo / ".git" / "logs" / "HEAD"
    with log.open("ab") as handle:
        handle.truncate(300 * 1024 * 1024)  # sparse: ~0 bytes on disk
    result = probe(repo)
    assert result["maxrss_mb"] < 200, result


def test_huge_valid_reflog_keeps_newest_lines_only(tmp_path):
    from bench.synthetic_repo import build_synthetic_repo

    repo = build_synthetic_repo(tmp_path, reflog_entries=20_000, commits=50, branches=2, span_days=30)
    result = probe(repo, GIT_TELEMETRY_INDEX_MAX_READ_BYTES="262144")  # 256 KiB
    # ~110 bytes a line: 256 KiB holds ~2,400 of the 20,000 lines.
    assert 500 < result["events"] < 5_000, result


async def test_too_many_reflog_files_falls_back(repo_with_history, monkeypatch):
    monkeypatch.setattr(sync_module, "MAX_SOURCES", 3)
    heads = repo_with_history / ".git" / "logs" / "refs" / "heads"
    for i in range(10):
        (heads / f"b{i}").write_text("")
    provider = await provider_for(str(repo_with_history))
    assert provider.index_state == "unavailable"


async def test_wide_ref_tree_gets_no_watcher(repo_with_history, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_WATCH_MAX_DIRS", "50")
    base = repo_with_history / ".git" / "refs" / "heads" / "wide"
    for i in range(80):
        (base / f"d{i}").mkdir(parents=True)
    layout = await discover_layout(str(repo_with_history))
    watcher = RepoWatcher(layout)
    watcher.start()
    assert watcher.healthy is False and watcher.clean() is False
    await watcher.close()
    provider = await provider_for(str(repo_with_history))
    assert provider.index_state in {"cold", "warm"}


def test_history_append_over_budget_is_bounded(tmp_path, monkeypatch):
    from git_telemetry_mcp.index import history

    history.reset()
    monkeypatch.setenv("GIT_TELEMETRY_MAX_HISTORY_BYTES", "4096")
    path = tmp_path / ".zsh_history"
    path.write_text(": 1700000000:0;first\n")
    history.history_commands(path, 0, 2_000_000_000)
    with path.open("a") as handle:
        handle.write("".join(f": {1700000001 + i}:0;cmd-{i}\n" for i in range(50_000)))
    result = history.history_commands(path, 0, 2_000_000_000)
    assert history.last_ingest_lines() < 500
    assert result.truncated is True
    assert result.commands[-1]["command"] == "cmd-49999"
    history.reset()


async def test_index_file_has_no_raw_ref_names_or_paths(tmp_path):
    repo = _make_repo(tmp_path / "atrest")
    token = "ghp_" + "Z" * 36
    git(repo, "checkout", "-q", "-b", f"feature/{token}")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "on secret branch")
    provider = await provider_for(str(repo))
    await provider.events_between(FAR_PAST, FAR_FUTURE)
    layout = await discover_layout(str(repo))
    path = index_path(layout.git_dir)
    with sqlite3.connect(path) as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    await registry.close_all()
    raw = b"".join(p.read_bytes() for p in path.parent.iterdir())
    assert token.encode() not in raw
    assert str(layout.git_dir).encode() not in raw
