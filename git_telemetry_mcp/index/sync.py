"""Bring an ``IndexStore`` up to date with the repository on disk.

Two kinds of change are tracked separately so the common case stays cheap:

* **Reflog appends** (checkouts, commits, resets): new bytes of each file
  under ``logs/`` are parsed directly, with no git subprocess.
* **Ref changes** (a branch moved, was created or deleted): detected from a
  stat fingerprint of ``packed-refs``, loose refs and HEAD files. Only then is
  git asked which commits are reachable, and only commits the index has not
  seen are fetched.

The result must equal what ``GitTemporalProvider`` builds from
``git reflog --all`` / ``log --all`` / ``stash list`` / ``for-each-ref``.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from git_telemetry_mcp.index.reflog_files import (
    parse_reflog_line,
    read_appended,
    shorten_ref,
)
from git_telemetry_mcp.index.store import EventRow, IndexStore, make_event_row
from git_telemetry_mcp.process import run_git
from git_telemetry_mcp.temporal import (
    _MAX_EVENTS,
    BRANCH_FORMAT,
    COMMIT_FORMAT,
    _event,
    parse_branch_lines,
    parse_commit_lines,
)

__all__ = ["MAX_INDEX_COMMITS", "RepoLayout", "SyncReport", "discover_layout", "sync"]

MAX_INDEX_COMMITS = 50_000
# Above this many new commits one ``log --all`` beats passing ids as arguments.
_INCREMENTAL_COMMIT_LIMIT = 256
_GIT_OUTPUT_BYTES = 64 * 1024 * 1024
_REFS_META_KEY = "refs_fingerprint"
_INSERT_BATCH = 5_000
_LAYOUT_CACHE_SIZE = 64


@dataclass(frozen=True)
class RepoLayout:
    worktree: Path
    git_dir: Path
    common_dir: Path
    reftable: bool


@dataclass
class SyncReport:
    reflog_lines: int = 0
    refs_changed: bool = False
    rebuilt_sources: list[str] = field(default_factory=list)
    commits_added: int = 0
    commits_removed: int = 0
    commits_full_reload: bool = False
    cold: bool = False


_LAYOUTS: OrderedDict[str, RepoLayout] = OrderedDict()


async def discover_layout(repo_path: str) -> RepoLayout | None:
    """Locate the worktree, its git dir and the shared common dir."""
    try:
        key = os.path.realpath(repo_path)
    except (OSError, ValueError):
        return None
    cached = _LAYOUTS.get(key)
    if cached is not None and cached.git_dir.is_dir():
        _LAYOUTS.move_to_end(key)
        return cached
    result = await run_git(
        repo_path,
        ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"],
    )
    lines = result.stdout.decode(errors="replace").splitlines()
    if result.returncode != 0 or len(lines) != 3:
        return None
    git_dir, common_dir, worktree = (Path(line) for line in lines)
    layout = RepoLayout(
        worktree=worktree,
        git_dir=git_dir,
        common_dir=common_dir,
        reftable=(common_dir / "reftable").is_dir(),
    )
    _LAYOUTS[key] = layout
    while len(_LAYOUTS) > _LAYOUT_CACHE_SIZE:
        _LAYOUTS.popitem(last=False)
    return layout


# --- sources ----------------------------------------------------------------


@dataclass(frozen=True)
class _Source:
    key: str  # path relative to the common dir; stable across processes
    path: Path
    ref: str  # display name before shortening ("HEAD", "refs/heads/main", ...)


def _relative(layout: RepoLayout, path: Path) -> str:
    return path.relative_to(layout.common_dir).as_posix()


def _walk_files(root: Path) -> list[Path]:
    """Regular files under ``root``; symlinked files and directories skipped."""
    found: list[Path] = []
    if not root.is_dir() or root.is_symlink():
        return found
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not Path(directory, d).is_symlink()]
        for name in filenames:
            path = Path(directory, name)
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    found.append(path)
            except OSError:
                continue
    return found


def _worktree_dirs(layout: RepoLayout) -> list[Path]:
    root = layout.common_dir / "worktrees"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())


def _reflog_sources(layout: RepoLayout) -> list[_Source]:
    """Every reflog ``git reflog --all`` reads, named as git names it from
    this worktree (``HEAD``, ``main-worktree/HEAD``, ``worktrees/<n>/HEAD``)."""
    sources: list[_Source] = []
    current = layout.git_dir.resolve()
    linked = current != layout.common_dir.resolve()
    main_head = layout.common_dir / "logs" / "HEAD"
    sources.append(_Source(_relative(layout, main_head), main_head, "main-worktree/HEAD" if linked else "HEAD"))
    for wt in _worktree_dirs(layout):
        head = wt / "logs" / "HEAD"
        name = "HEAD" if wt.resolve() == current else f"worktrees/{wt.name}/HEAD"
        sources.append(_Source(_relative(layout, head), head, name))
    logs_root = layout.common_dir / "logs"
    for path in _walk_files(logs_root / "refs"):
        sources.append(_Source(_relative(layout, path), path, path.relative_to(logs_root).as_posix()))
    return [s for s in sources if s.path.is_file() and not s.path.is_symlink()]


def _known_refs(layout: RepoLayout, sources: list[_Source]) -> frozenset[str]:
    known = {s.ref for s in sources if s.ref.startswith("refs/")}
    for path in _walk_files(layout.common_dir / "refs"):
        known.add(path.relative_to(layout.common_dir).as_posix())
    try:
        with (layout.common_dir / "packed-refs").open("rb") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) == 2 and not line.startswith((b"#", b"^")):
                    known.add(parts[1].decode(errors="replace"))
    except OSError:
        pass
    return frozenset(known)


def _rows_for_lines(source: _Source, lines: list[bytes], start_offset: int, short: str) -> list[EventRow]:
    rows: list[EventRow] = []
    offset = start_offset
    is_stash = source.ref == "refs/stash"
    for line in lines:
        event = parse_reflog_line(line, ref=source.ref, short=short)
        if event is not None:
            rows.append(make_event_row(event, source=source.key, seq=offset))
            if is_stash:
                new = line.split(b" ", 2)[1].decode(errors="replace")
                stash = _event(
                    "stash",
                    datetime.fromisoformat(event["timestamp"]),
                    anchor=new,
                    sha=new[:12],
                    message=event.get("message"),
                )
                rows.append(make_event_row(stash, source=source.key, seq=offset))
        offset += len(line)
    return rows


def _ingest_reflogs(store: IndexStore, layout: RepoLayout, report: SyncReport) -> None:
    sources = _reflog_sources(layout)
    stored = store.sources()
    current_keys = {s.key for s in sources}
    for key in stored.keys() - current_keys:
        store.delete_source(key)
        report.rebuilt_sources.append(key)
    known: frozenset[str] | None = None
    for source in sources:
        prev = stored.get(source.key)
        try:
            info = source.path.lstat()
        except OSError:
            continue
        if prev is not None and (prev.inode, prev.size, prev.mtime_ns) == (
            info.st_ino, info.st_size, info.st_mtime_ns,
        ):
            continue
        try:
            lines, state, rewritten = read_appended(source.path, prev, key=source.key)
        except OSError:
            continue
        if rewritten:
            store.delete_source(source.key)
            report.rebuilt_sources.append(source.key)
        if lines:
            if known is None:
                known = _known_refs(layout, sources)
            short = shorten_ref(source.ref, known)
            start = 0 if (prev is None or rewritten) else prev.offset
            rows = _rows_for_lines(source, lines, start, short)
            for i in range(0, len(rows), _INSERT_BATCH):
                store.upsert_events(rows[i : i + _INSERT_BATCH])
            report.reflog_lines += len(lines)
        store.put_source(state)


def _refs_fingerprint(layout: RepoLayout) -> str:
    paths = [layout.common_dir / "packed-refs", layout.common_dir / "HEAD", layout.git_dir / "HEAD"]
    paths += [wt / "HEAD" for wt in _worktree_dirs(layout)]
    paths += _walk_files(layout.common_dir / "refs")
    digest = hashlib.sha256()
    for path in sorted(set(paths)):
        try:
            info = path.lstat()
            digest.update(f"{path}\0{info.st_ino}\0{info.st_size}\0{info.st_mtime_ns}\n".encode())
        except OSError:
            digest.update(f"{path}\0missing\n".encode())
    return digest.hexdigest()


# --- git-backed parts ---------------------------------------------------------


async def _git(layout: RepoLayout, *args: str) -> bytes:
    result = await run_git(layout.worktree, list(args), max_output=_GIT_OUTPUT_BYTES)
    return result.stdout if result.returncode == 0 else b""


async def _sync_commits(store: IndexStore, layout: RepoLayout, report: SyncReport) -> None:
    indexed = await asyncio.to_thread(store.keys_of_type, "commit")
    if indexed:
        listing = await _git(layout, "rev-list", "--all", f"--max-count={MAX_INDEX_COMMITS}")
        reachable = set(listing.decode(errors="replace").split())
        added = reachable - indexed
        removed = indexed - reachable
        if len(added) <= _INCREMENTAL_COMMIT_LIMIT:
            if added:
                raw = await _git(
                    layout, "log", "--no-walk=unsorted", "--date=iso-strict",
                    f"--format={COMMIT_FORMAT}", *sorted(added), "--",
                )
                events = parse_commit_lines(raw, limit=MAX_INDEX_COMMITS)
                await asyncio.to_thread(
                    store.upsert_events,
                    [make_event_row(e, source="commits", seq=0) for e in events],
                )
            await asyncio.to_thread(store.delete_keys, "commit", removed)
            report.commits_added, report.commits_removed = len(added), len(removed)
            return
    raw = await _git(
        layout, "log", "--all", f"--max-count={MAX_INDEX_COMMITS}", "--date=iso-strict",
        f"--format={COMMIT_FORMAT}",
    )
    events = parse_commit_lines(raw, limit=MAX_INDEX_COMMITS)
    rows = [make_event_row(e, source="commits", seq=0) for e in events]
    await asyncio.to_thread(store.replace_type, "commit", rows)
    report.commits_full_reload = True
    report.commits_added = len(rows)


async def _sync_branches(store: IndexStore, layout: RepoLayout) -> None:
    raw = await _git(
        layout, "for-each-ref", f"--count={_MAX_EVENTS}", "refs/heads", f"--format={BRANCH_FORMAT}",
    )
    rows = [make_event_row(e, source="branches", seq=0) for e in parse_branch_lines(raw)]
    await asyncio.to_thread(store.replace_type, "branch", rows)


async def sync(store: IndexStore, layout: RepoLayout, *, max_events: int = 200_000) -> SyncReport:
    """Ingest whatever changed since the last sync. Callers serialize per repo."""
    report = SyncReport()
    report.cold = not await asyncio.to_thread(store.sources)
    await asyncio.to_thread(_ingest_reflogs, store, layout, report)
    fingerprint = await asyncio.to_thread(_refs_fingerprint, layout)
    if fingerprint != await asyncio.to_thread(store.get_meta, _REFS_META_KEY):
        report.refs_changed = True
        await _sync_commits(store, layout, report)
        await _sync_branches(store, layout)
        await asyncio.to_thread(store.set_meta, _REFS_META_KEY, fingerprint)
    await asyncio.to_thread(store.trim, max_events)
    return report
