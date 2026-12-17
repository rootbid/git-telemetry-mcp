"""Phase 3: watchfiles accelerator. Correctness never depends on it."""

import asyncio
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from starlette.requests import Request

from git_telemetry_mcp import server
from git_telemetry_mcp.index import registry
from git_telemetry_mcp.index.registry import provider_for
from git_telemetry_mcp.index.sync import discover_layout
from git_telemetry_mcp.index.watcher import RepoWatcher


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


async def eventually(predicate, timeout: float = 8.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


@pytest.fixture
def watchers_on():
    registry.enable_watchers(True)
    yield
    registry.enable_watchers(False)


async def _watcher_for(repo: Path) -> RepoWatcher:
    layout = await discover_layout(str(repo))
    watcher = RepoWatcher(layout)
    watcher.start()
    await eventually(lambda: watcher.ready)
    return watcher


async def test_watcher_marks_dirty_on_checkout(repo_with_history):
    watcher = await _watcher_for(repo_with_history)
    try:
        watcher.mark_synced(watcher.generation())
        assert watcher.clean()
        await asyncio.to_thread(git, repo_with_history, "checkout", "-q", "feature/test")
        await eventually(lambda: not watcher.clean())
    finally:
        await watcher.close()


async def test_watcher_ignores_unrelated_git_writes(repo_with_history):
    watcher = await _watcher_for(repo_with_history)
    try:
        watcher.mark_synced(watcher.generation())
        (repo_with_history / "new_file.txt").write_text("x\n")
        await asyncio.to_thread(git, repo_with_history, "add", "new_file.txt")  # writes .git/index
        await asyncio.sleep(1.0)
        assert watcher.clean()
    finally:
        await watcher.close()


async def test_sync_started_before_ready_does_not_mark_clean(repo_with_history):
    layout = await discover_layout(str(repo_with_history))
    watcher = RepoWatcher(layout)
    assert watcher.ready is False
    watcher.mark_synced(watcher.generation())  # ignored: not ready yet
    watcher.start()
    try:
        await eventually(lambda: watcher.ready)
        assert not watcher.clean()
    finally:
        await watcher.close()


async def _until_clean(repo: Path) -> RepoWatcher:
    async def settled() -> RepoWatcher | None:
        await provider_for(str(repo))
        entry = registry._entry_for_path(str(repo))
        watcher = entry.watcher if entry else None
        return watcher if watcher is not None and watcher.clean() else None

    for _ in range(160):
        watcher = await settled()
        if watcher is not None:
            return watcher
        await asyncio.sleep(0.05)
    raise AssertionError("watcher never became clean")


async def test_clean_watcher_skips_stat_walk(repo_with_history, watchers_on, monkeypatch):
    await _until_clean(repo_with_history)

    async def must_not_sync(*_args, **_kwargs):
        raise AssertionError("sync ran although the watcher saw no change")

    monkeypatch.setattr(registry, "sync", must_not_sync)
    provider = await provider_for(str(repo_with_history))
    assert provider.index_state == "warm"


async def test_change_triggers_prewarm(repo_with_history, watchers_on):
    watcher = await _until_clean(repo_with_history)
    await asyncio.to_thread(git, repo_with_history, "commit", "-q", "--allow-empty", "-m", "prewarm me")
    await eventually(lambda: not watcher.clean() or watcher.generation() > 0)
    # The background sync catches up without any request arriving.
    await eventually(watcher.clean)
    provider = await provider_for(str(repo_with_history))
    events, _ = await provider.events_between(
        datetime(1970, 1, 2, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC)
    )
    assert any(e.get("message") == "prewarm me" for e in events if e["type"] == "commit")


async def test_dead_watcher_falls_back_to_sync(repo_with_history, watchers_on, monkeypatch):
    watcher = await _until_clean(repo_with_history)
    await watcher.close()
    assert watcher.healthy is False and not watcher.clean()
    calls = []
    real_sync = registry.sync

    async def counting_sync(*args, **kwargs):
        calls.append(1)
        return await real_sync(*args, **kwargs)

    monkeypatch.setattr(registry, "sync", counting_sync)
    await provider_for(str(repo_with_history))
    assert calls


async def test_registry_evicts_and_closes_watchers(repo_with_history, temp_git_repo, watchers_on, monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_TELEMETRY_INDEX_MAX_REPOS", "1")
    await provider_for(str(repo_with_history))
    first = registry._entry_for_path(str(repo_with_history)).watcher
    other = tmp_path / "other"
    await asyncio.to_thread(subprocess.run, ["git", "clone", "-q", str(temp_git_repo), str(other)], check=True)
    await provider_for(str(other))
    await eventually(lambda: first.healthy is False)
    assert registry.health()["watchers"] == 1


async def test_watchers_disabled_by_env(repo_with_history, monkeypatch):
    monkeypatch.setenv("GIT_TELEMETRY_WATCH", "0")
    registry.enable_watchers(True)
    try:
        await provider_for(str(repo_with_history))
        assert registry._entry_for_path(str(repo_with_history)).watcher is None
    finally:
        registry.enable_watchers(False)


async def test_lifespan_closes_watchers(repo_with_history):
    async with server.lifespan(server.app):
        await provider_for(str(repo_with_history))
        assert registry.health()["watchers"] == 1
    assert registry.health() == {"repos": 0, "watchers": 0, "unhealthy": 0}


def _health_request() -> Request:
    scope = {
        "type": "http", "method": "GET", "path": "/health", "raw_path": b"/health",
        "query_string": b"", "headers": [(b"host", b"127.0.0.1:8787")],
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8787), "scheme": "http",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


async def test_health_reports_index_without_paths(repo_with_history, monkeypatch):
    monkeypatch.delenv("GIT_TELEMETRY_AUTH_TOKEN", raising=False)
    await provider_for(str(repo_with_history))
    response = await server.health(_health_request())
    body = json.loads(response.body)
    assert body["index"] == {"repos": 1, "watchers": 0, "unhealthy": 0}
    assert str(repo_with_history) not in response.body.decode()
