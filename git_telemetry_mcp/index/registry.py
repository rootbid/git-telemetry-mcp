"""Choose the chronology source for a repository: the index when it can be
used, otherwise ``GitTemporalProvider``.

The index is acceleration only. Any failure to open, sync or read it is
logged once per repository and answered from git directly, so a broken cache
can slow a request down but never fail it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from git_telemetry_mcp.index.provider import IndexedTemporalProvider, is_corruption
from git_telemetry_mcp.index.reflog_files import DEFAULT_MAX_READ_BYTES
from git_telemetry_mcp.index.store import IndexStore
from git_telemetry_mcp.index.sync import (
    RepoLayout,
    SyncReport,
    discover_layout,
    head_source_key,
    sync,
)
from git_telemetry_mcp.index.watcher import RepoWatcher
from git_telemetry_mcp.privacy import scrub_fingerprint
from git_telemetry_mcp.temporal import GitTemporalProvider, TemporalProvider

__all__ = [
    "close_all",
    "enable_watchers",
    "health",
    "index_dir",
    "index_enabled",
    "index_path",
    "provider_for",
    "reset",
]

logger = logging.getLogger(__name__)

_DEFAULT_MAX_REPOS = 8
_DEFAULT_MAX_EVENTS = 200_000


@dataclass
class _Entry:
    layout: RepoLayout
    store: IndexStore
    lock: asyncio.Lock | None = None
    lock_loop: asyncio.AbstractEventLoop | None = None
    last_report: SyncReport | None = None
    file_id: tuple[int, int] | None = None
    watcher: RepoWatcher | None = None
    extras: dict[str, object] = field(default_factory=dict)

    def lock_for_running_loop(self) -> asyncio.Lock:
        # asyncio locks bind to one event loop; tests and embedders may run
        # several loops over the life of the process.
        loop = asyncio.get_running_loop()
        if self.lock is None or self.lock_loop is not loop:
            self.lock, self.lock_loop = asyncio.Lock(), loop
        return self.lock


_ENTRIES: OrderedDict[str, _Entry] = OrderedDict()
_WARNED: set[str] = set()
# Watchers only run inside a live server (the Starlette lifespan turns them
# on); one-shot callers and tests get the plain stat-walk sync.
_WATCHERS_ENABLED = False


def enable_watchers(enabled: bool) -> None:
    global _WATCHERS_ENABLED
    _WATCHERS_ENABLED = enabled


def _start_watcher(entry: _Entry) -> None:
    if not (_WATCHERS_ENABLED and _env_flag("GIT_TELEMETRY_WATCH")):
        return

    async def prewarm() -> None:
        async with entry.lock_for_running_loop():
            await _sync_entry(entry)

    entry.watcher = RepoWatcher(entry.layout, on_change=prewarm)
    entry.watcher.start()


def _drop(entry: _Entry) -> None:
    # The store is not closed: a request may still read from it. The
    # connection closes when the last reference goes away.
    if entry.watcher is not None:
        entry.watcher.close_nowait()


def _discard(entry: _Entry) -> None:
    """Forget a damaged index and delete its files so the next call rebuilds.

    The store is left for GC to close: a request may still be reading it.
    """
    key = os.path.realpath(entry.layout.git_dir)
    if _ENTRIES.get(key) is entry:
        del _ENTRIES[key]
    _drop(entry)
    path = entry.store.path
    if path is not None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            with contextlib.suppress(OSError):
                os.unlink(f"{path}{suffix}")


def _env_flag(name: str, default: bool = True) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, "")))
    except ValueError:
        return default


def index_enabled() -> bool:
    return _env_flag("GIT_TELEMETRY_INDEX")


def index_dir() -> Path:
    configured = os.getenv("GIT_TELEMETRY_INDEX_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    cache = os.getenv("XDG_CACHE_HOME", "").strip()
    base = Path(cache).expanduser() if cache else Path.home() / ".cache"
    return base / "git-telemetry-mcp" / "index"


def index_path(git_dir: Path) -> Path:
    digest = hashlib.sha256(os.path.realpath(git_dir).encode("utf-8")).hexdigest()
    return index_dir() / f"{digest[:32]}.sqlite3"


def _open_store(layout: RepoLayout) -> IndexStore:
    fingerprint = scrub_fingerprint()
    try:
        return IndexStore.open(
            index_path(layout.git_dir), git_dir=str(layout.git_dir), scrub_fingerprint=fingerprint
        )
    except Exception as exc:  # noqa: BLE001 - unwritable/hostile cache dir: use memory
        _warn_once(str(layout.git_dir), f"index file unavailable ({exc}); using memory")
        return IndexStore.open(None, git_dir=str(layout.git_dir), scrub_fingerprint=fingerprint)


def _file_id(store: IndexStore) -> tuple[int, int] | None:
    if store.path is None:
        return None
    try:
        info = os.stat(store.path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _still_current(entry: _Entry) -> bool:
    """False when the index file was deleted or replaced under us (a user
    wiping the cache); writing on would go to an unlinked file."""
    return entry.store.path is None or _file_id(entry.store) == entry.file_id


async def _entry_for(layout: RepoLayout) -> _Entry:
    key = os.path.realpath(layout.git_dir)
    entry = _ENTRIES.get(key)
    if entry is not None and not _still_current(entry):
        del _ENTRIES[key]
        _drop(entry)
        entry = None
    if entry is None:
        store = await asyncio.to_thread(_open_store, layout)
        # Another request may have registered this repository while we
        # awaited; keep theirs so only one store and one watcher exist.
        existing = _ENTRIES.get(key)
        if existing is not None:
            with contextlib.suppress(sqlite3.Error):
                store.close()
            entry = existing
        else:
            entry = _Entry(layout=layout, store=store, file_id=_file_id(store))
            _ENTRIES[key] = entry
            _start_watcher(entry)
            limit = _env_int("GIT_TELEMETRY_INDEX_MAX_REPOS", _DEFAULT_MAX_REPOS)
            while len(_ENTRIES) > limit:
                _drop(_ENTRIES.popitem(last=False)[1])
    _ENTRIES.move_to_end(key)
    return entry


def _warn_once(key: str, message: str) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    logger.warning("git-telemetry index: %s", message)


def _fallback(repo_path: str, state: str) -> GitTemporalProvider:
    provider = GitTemporalProvider(repo_path)
    provider.index_state = state
    return provider


async def provider_for(repo_path: str) -> TemporalProvider:
    """Return a synced index provider, or the subprocess provider."""
    if not index_enabled():
        return _fallback(repo_path, "disabled")
    layout: RepoLayout | None = None
    try:
        layout = await discover_layout(repo_path)
        if layout is None or layout.reftable:
            return _fallback(repo_path, "unavailable")
        entry = await _entry_for(layout)
        async with entry.lock_for_running_loop():
            report = await _sync_entry(entry)
        return IndexedTemporalProvider(
            repo_path,
            entry.store,
            "cold" if report.cold else "warm",
            head_source=head_source_key(layout),
            on_corrupt=lambda: _discard(entry),
        )
    except Exception as exc:  # noqa: BLE001 - the cache must never fail a request
        key = str(layout.git_dir) if layout else os.fspath(repo_path)
        failed = _ENTRIES.get(os.path.realpath(key))
        if failed is not None:
            if is_corruption(exc):
                _discard(failed)  # a damaged file is deleted, never kept
            else:
                _ENTRIES.pop(os.path.realpath(key), None)
                _drop(failed)
        _warn_once(key, f"falling back to git ({type(exc).__name__}: {exc})")
        return _fallback(repo_path, "unavailable")


async def _sync_entry(entry: _Entry) -> SyncReport:
    """Sync unless a healthy watcher proves nothing changed. Hold the lock."""
    watcher = entry.watcher
    if watcher is not None and watcher.clean():
        report = SyncReport()
    else:
        # Snapshot before reading the repository: a change that lands during
        # the sync then differs from the snapshot and keeps the entry dirty.
        generation = watcher.generation() if watcher is not None else 0
        sentinel = watcher.sentinel() if watcher is not None else ()
        ready = watcher is not None and watcher.ready
        report = await sync(
            entry.store,
            entry.layout,
            max_events=_env_int("GIT_TELEMETRY_INDEX_MAX_EVENTS", _DEFAULT_MAX_EVENTS, 1000),
            read_cap=_env_int(
                "GIT_TELEMETRY_INDEX_MAX_READ_BYTES", DEFAULT_MAX_READ_BYTES, 4096
            ),
        )
        if watcher is not None and ready:
            watcher.mark_synced(generation, sentinel)
    entry.last_report = report
    return report


def _entry_for_path(repo_path: str) -> _Entry | None:
    target = os.path.realpath(repo_path)
    for entry in _ENTRIES.values():
        if target in (os.path.realpath(entry.layout.worktree), os.path.realpath(entry.layout.git_dir)):
            return entry
    return None


def last_report(repo_path: str) -> SyncReport | None:
    """Most recent sync report for an already-registered repository."""
    entry = _entry_for_path(repo_path)
    return entry.last_report if entry is not None else None


def health() -> dict[str, int]:
    """Counts only; no paths, so ``/health`` reveals nothing about repos."""
    watchers = [entry.watcher for entry in _ENTRIES.values() if entry.watcher is not None]
    healthy = sum(1 for watcher in watchers if watcher.healthy)
    return {"repos": len(_ENTRIES), "watchers": healthy, "unhealthy": len(watchers) - healthy}


async def close_all() -> None:
    """Stop every watcher and forget every repository (server shutdown)."""
    entries = list(_ENTRIES.values())
    _ENTRIES.clear()
    for entry in entries:
        if entry.watcher is not None:
            await entry.watcher.close()
        with contextlib.suppress(sqlite3.Error):
            entry.store.close()


def reset() -> None:
    """Forget every registered repository (tests)."""
    for entry in _ENTRIES.values():
        if entry.watcher is not None:
            entry.watcher.close_nowait()
        with contextlib.suppress(sqlite3.Error):
            entry.store.close()
    _ENTRIES.clear()
    _WARNED.clear()
