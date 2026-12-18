"""Phase 3 sync: reflog files tailed directly, refs re-read only on change."""

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from git_telemetry_mcp.index.reflog_files import (
    parse_reflog_line,
    read_appended,
    shorten_ref,
)
from git_telemetry_mcp.index.store import IndexStore
from git_telemetry_mcp.index.sync import discover_layout, sync
from git_telemetry_mcp.privacy import scrub_fingerprint
from git_telemetry_mcp.temporal import GitTemporalProvider

FAR_PAST = datetime(1970, 1, 2, tzinfo=UTC)
FAR_FUTURE = datetime(2100, 1, 1, tzinfo=UTC)
OLD = "1" * 40
NEW = "2" * 40


def git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    if date:
        env["GIT_COMMITTER_DATE"] = date
        env["GIT_AUTHOR_DATE"] = date
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout


def canonical(events: list[dict]) -> list[tuple]:
    keys = ("type", "timestamp", "anchor", "sha", "message", "action", "selector", "author", "branch")
    return sorted(tuple(str(e.get(k)) for k in keys) for e in events)


async def _store_for(repo: Path) -> tuple[IndexStore, object]:
    layout = await discover_layout(str(repo))
    assert layout is not None
    store = IndexStore.open(None, git_dir=str(layout.git_dir), scrub_fingerprint=scrub_fingerprint())
    return store, layout


async def assert_parity(repo: Path, store: IndexStore) -> None:
    indexed, truncated = store.window(FAR_PAST, FAR_FUTURE, limit=100_000)
    assert truncated is False
    oracle = await GitTemporalProvider(str(repo)).events()
    assert canonical(indexed) == canonical(oracle)


# --- reflog_files -------------------------------------------------------


@pytest.mark.parametrize(
    ("ref", "short"),
    [
        ("HEAD", "HEAD"),
        ("refs/heads/main", "main"),
        ("refs/heads/feature/x", "feature/x"),
        ("refs/remotes/origin/main", "origin/main"),
        ("refs/remotes/origin/HEAD", "origin"),
        ("refs/tags/v1.0", "v1.0"),
        ("refs/stash", "stash"),
        ("refs/notes/commits", "notes/commits"),
        ("worktrees/wt/HEAD", "worktrees/wt/HEAD"),
    ],
)
def test_shorten_ref(ref, short):
    assert shorten_ref(ref) == short


def test_shorten_ref_keeps_ambiguous_names_qualified():
    known = frozenset({"refs/heads/v1", "refs/tags/v1"})
    assert shorten_ref("refs/heads/v1", known) == "heads/v1"
    assert shorten_ref("refs/tags/v1", known) == "tags/v1"


@pytest.mark.parametrize(
    ("ref", "selector"),
    [
        ("HEAD", "HEAD@{2026-12-17T21:26:52+05:30}"),
        ("refs/heads/main", "main@{2026-12-17T21:26:52+05:30}"),
        ("refs/remotes/origin/HEAD", "origin@{2026-12-17T21:26:52+05:30}"),
        ("refs/stash", "stash@{2026-12-17T21:26:52+05:30}"),
    ],
)
def test_parse_reflog_line_matches_git_format(ref, selector):
    line = f"{OLD} {NEW} A Person <a@example.com> 1797523012 +0530\tcheckout: moving from main to x\n"
    event = parse_reflog_line(line.encode(), ref=ref)
    assert event == {
        "type": "reflog",
        "timestamp": "2026-12-17T15:56:52+00:00",
        "date": "2026-12-17T15:56:52+00:00",
        "anchor": selector,
        "action": "checkout",
        "sha": NEW[:12],
        "message": "checkout: moving from main to x",
        "selector": selector,
    }


def test_parse_reflog_line_without_message():
    event = parse_reflog_line(f"{OLD} {NEW} A <a@b> 1797523012 +0000\n".encode(), ref="HEAD")
    assert event is not None
    assert "message" not in event and event["action"] == "unknown"


@pytest.mark.parametrize("bad", [b"", b"garbage\n", f"{OLD} {NEW} A <a@b> notanumber +0000\tx\n".encode()])
def test_parse_reflog_line_rejects_malformed(bad):
    assert parse_reflog_line(bad, ref="HEAD") is None


def test_read_appended_handles_partial_line(tmp_path):
    path = tmp_path / "HEAD"
    path.write_bytes(b"one\ntwo\nthr")
    lines, state, rewritten = read_appended(path, None, key="HEAD")
    assert lines == [b"one\n", b"two\n"] and rewritten is False
    assert state.offset == 8
    with path.open("ab") as handle:
        handle.write(b"ee\nfour\n")
    lines, state, rewritten = read_appended(path, state, key="HEAD")
    assert lines == [b"three\n", b"four\n"] and rewritten is False


def test_read_appended_detects_rewrite(tmp_path):
    path = tmp_path / "HEAD"
    path.write_bytes(b"one\ntwo\n")
    _, state, _ = read_appended(path, None, key="HEAD")
    path.write_bytes(b"ONE\ntwo\nthree\n")  # same inode, grew, but head changed
    lines, _, rewritten = read_appended(path, state, key="HEAD")
    assert rewritten is True and lines == [b"ONE\n", b"two\n", b"three\n"]


def test_read_appended_detects_truncation(tmp_path):
    path = tmp_path / "HEAD"
    path.write_bytes(b"one\ntwo\n")
    _, state, _ = read_appended(path, None, key="HEAD")
    path.write_bytes(b"x\n")
    lines, _, rewritten = read_appended(path, state, key="HEAD")
    assert rewritten is True and lines == [b"x\n"]


def test_read_appended_refuses_symlink(tmp_path):
    target = tmp_path / "secret"
    target.write_text("not a reflog\n")
    link = tmp_path / "HEAD"
    link.symlink_to(target)
    with pytest.raises(OSError):
        read_appended(link, None, key="HEAD")


# --- sync -----------------------------------------------------------------


async def test_cold_sync_matches_subprocess_provider(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    report = await sync(store, layout)
    assert report.reflog_lines > 0 and report.refs_changed is True
    await assert_parity(repo_with_history, store)


async def test_sync_incremental_appends_only_new_lines(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    await sync(store, layout)
    idle = await sync(store, layout)
    assert idle.reflog_lines == 0 and idle.refs_changed is False
    git(repo_with_history, "checkout", "-q", "feature/test")
    report = await sync(store, layout)
    assert report.reflog_lines == 1  # only HEAD moved; no branch log changed
    await assert_parity(repo_with_history, store)


async def test_sync_new_commit_fetches_only_new(repo_with_history, monkeypatch):
    store, layout = await _store_for(repo_with_history)
    await sync(store, layout)
    git(repo_with_history, "commit", "-q", "--allow-empty", "-m", "fresh")
    report = await sync(store, layout)
    assert report.refs_changed is True and report.commits_added == 1
    assert report.commits_full_reload is False
    await assert_parity(repo_with_history, store)


async def test_sync_rebuilds_rewritten_reflog(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    await sync(store, layout)
    git(repo_with_history, "reflog", "expire", "--expire=now", "--all")
    report = await sync(store, layout)
    assert report.rebuilt_sources
    await assert_parity(repo_with_history, store)


async def test_sync_drops_deleted_ref_log(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    await sync(store, layout)
    git(repo_with_history, "branch", "-D", "feature/test")
    before = len(store.sources())
    await sync(store, layout)
    assert len(store.sources()) == before - 1
    await assert_parity(repo_with_history, store)


async def test_sync_rewound_ref_removes_unreachable_commits(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    git(repo_with_history, "commit", "-q", "--allow-empty", "-m", "doomed")
    await sync(store, layout)
    git(repo_with_history, "reset", "-q", "--hard", "HEAD~1")
    git(repo_with_history, "stash", "clear")
    git(repo_with_history, "reflog", "expire", "--expire-unreachable=now", "--all")
    git(repo_with_history, "gc", "-q", "--prune=now")
    await sync(store, layout)
    messages = {e.get("message") for e in store.window(FAR_PAST, FAR_FUTURE, 1000)[0] if e["type"] == "commit"}
    assert "doomed" not in messages
    await assert_parity(repo_with_history, store)


async def test_sync_detached_head_commit_is_indexed(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    await sync(store, layout)
    git(repo_with_history, "checkout", "-q", "--detach")
    git(repo_with_history, "commit", "-q", "--allow-empty", "-m", "detached work")
    await sync(store, layout)
    await assert_parity(repo_with_history, store)


async def test_sync_stash_appears_as_reflog_and_stash(repo_with_history):
    store, layout = await _store_for(repo_with_history)
    await sync(store, layout)
    types = {e["type"] for e in store.window(FAR_PAST, FAR_FUTURE, 1000)[0] if "stash" in str(e.get("selector", "")) or e["type"] == "stash"}
    assert types == {"reflog", "stash"}


async def test_sync_reflog_time_differs_from_commit_time(temp_git_repo):
    git(temp_git_repo, "commit", "-q", "--allow-empty", "-m", "old", date="2020-01-01T00:00:00Z")
    git(temp_git_repo, "checkout", "-q", "-b", "later", date="2024-06-01T12:00:00Z")
    store, layout = await _store_for(temp_git_repo)
    await sync(store, layout)
    await assert_parity(temp_git_repo, store)


async def test_sync_scrubs_secrets_in_reflog_messages(temp_git_repo):
    token = "ghp_" + "Q" * 36
    git(temp_git_repo, "commit", "-q", "--allow-empty", "-m", f"oops {token}")
    store, layout = await _store_for(temp_git_repo)
    await sync(store, layout)
    dump = repr(store.window(FAR_PAST, FAR_FUTURE, 1000)[0])
    assert token not in dump


async def test_sync_tolerates_non_utf8_reflog(temp_git_repo):
    log = temp_git_repo / ".git" / "logs" / "HEAD"
    with log.open("ab") as handle:
        handle.write(f"{OLD} {NEW} A <a@b> 1797523012 +0000\tcommit: caf\xe9\n".encode("latin-1"))
    store, layout = await _store_for(temp_git_repo)
    await sync(store, layout)
    messages = [e.get("message", "") for e in store.window(FAR_PAST, FAR_FUTURE, 1000)[0]]
    assert any(m.startswith("commit: caf") for m in messages)


async def test_discover_layout_rejects_non_repo(tmp_path):
    assert await discover_layout(str(tmp_path)) is None
