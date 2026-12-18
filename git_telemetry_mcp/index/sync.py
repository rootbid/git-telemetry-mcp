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
    DEFAULT_MAX_READ_BYTES,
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

__all__ = [
    "MAX_INDEX_COMMITS",
    "RepoLayout",
    "SyncError",
    "SyncReport",
    "discover_layout",
    "head_source_key",
    "source_key",
    "sync",
]

MAX_INDEX_COMMITS = 50_000
# Above this many new commits one ``log --all`` beats passing ids as arguments.
_INCREMENTAL_COMMIT_LIMIT = 256
_GIT_OUTPUT_BYTES = 64 * 1024 * 1024
_REFS_META_KEY = "refs_fingerprint"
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
    key: str  # opaque id of the path relative to the common dir
    path: str
    ref: str  # display name before shortening ("HEAD", "refs/heads/main", ...)
    info: os.stat_result


MAX_SOURCES = 10_000


def source_key(relative_path: str) -> str:
    """Opaque, stable id for a reflog file.

    Ref and worktree names are user data and can contain secrets; the index
    file must never hold them unredacted, so it stores only this digest.
    """
    return "src:" + hashlib.sha256(relative_path.encode("utf-8", "replace")).hexdigest()[:32]


# The warm path runs these walks on every query, so they use os.scandir with
# plain strings and reuse the stat results scandir already fetched.


def _plain_path(layout: RepoLayout, path: str) -> bool:
    """True when no component of ``path`` below the common dir is a symlink.

    ``O_NOFOLLOW`` only protects the last component. A checkout can symlink
    ``.git/logs`` (or ``worktrees``) at another repository, and following it
    would index and serve reflogs from outside the allowed roots.
    """
    common = str(layout.common_dir)
    try:
        relative = os.path.relpath(path, common)
    except ValueError:
        return False
    if relative.startswith(".."):
        return False
    current = common
    for part in relative.split(os.sep):
        if part in ("", "."):
            continue
        current = os.path.join(current, part)
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                return False
        except OSError:
            return False
    return True


def _lstat_regular(layout: RepoLayout, path: str) -> os.stat_result | None:
    if not _plain_path(layout, path):
        return None
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _scan_files(
    layout: RepoLayout, root: str, prefix: str = "", _top: bool = True
) -> list[tuple[str, str, os.stat_result]]:
    """``(path, relative name, lstat)`` of regular files under ``root``.

    Symlinked files and directories, including ``root`` itself and every
    parent up to the common dir, are skipped.
    """
    found: list[tuple[str, str, os.stat_result]] = []
    if _top and not _plain_path(layout, root):
        return found
    try:
        entries = list(os.scandir(root))
    except OSError:
        return found
    for entry in entries:
        name = f"{prefix}{entry.name}"
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                found.extend(_scan_files(layout, entry.path, f"{name}/", False))
            elif entry.is_file(follow_symlinks=False):
                found.append((entry.path, name, entry.stat(follow_symlinks=False)))
        except OSError:
            continue
        if len(found) > MAX_SOURCES:
            raise SyncError("too many files under refs or logs")
    return found


def head_source_key(layout: RepoLayout) -> str:
    """Store key of the current worktree's HEAD reflog."""
    return source_key(_relative(layout, os.path.join(layout.git_dir, "logs", "HEAD")))


def _relative(layout: RepoLayout, path: str) -> str:
    return Path(path).relative_to(layout.common_dir).as_posix()


def _worktree_dirs(layout: RepoLayout) -> list[str]:
    root = os.path.join(layout.common_dir, "worktrees")
    if not _plain_path(layout, root):
        return []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    return sorted(
        e.path for e in entries if not e.is_symlink() and e.is_dir(follow_symlinks=False)
    )


def _reflog_sources(layout: RepoLayout) -> list[_Source]:
    """Every reflog ``git reflog --all`` reads, named as git names it from
    this worktree (``HEAD``, ``main-worktree/HEAD``, ``worktrees/<n>/HEAD``)."""
    common = str(layout.common_dir)
    current = os.path.realpath(layout.git_dir)
    linked = current != os.path.realpath(common)
    heads = [(os.path.join(common, "logs", "HEAD"), "main-worktree/HEAD" if linked else "HEAD")]
    for wt in _worktree_dirs(layout):
        name = "HEAD" if os.path.realpath(wt) == current else f"worktrees/{os.path.basename(wt)}/HEAD"
        heads.append((os.path.join(wt, "logs", "HEAD"), name))
    sources: list[_Source] = []
    for path, ref in heads:
        info = _lstat_regular(layout, path)
        if info is not None:
            sources.append(_Source(source_key(_relative(layout, path)), path, ref, info))
    for path, name, info in _scan_files(layout, os.path.join(common, "logs", "refs"), "refs/"):
        sources.append(_Source(source_key(f"logs/{name}"), path, name, info))
    return sources


_PACKED_REFS_MAX_BYTES = 16 * 1024 * 1024


def _read_packed_refs(layout: RepoLayout) -> bytes:
    """Bounded read of ``packed-refs``; empty unless it is a plain regular file.

    A hostile checkout can make it a symlink to ``/dev/zero`` (endless data)
    or a FIFO (blocks forever), so it is opened without following symlinks
    and without blocking, and its type is checked on the open descriptor.
    """
    path = os.path.join(layout.common_dir, "packed-refs")
    if not _plain_path(layout, path):
        return b""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return b""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _PACKED_REFS_MAX_BYTES:
            return b""
        return os.pread(fd, _PACKED_REFS_MAX_BYTES, 0)
    except OSError:
        return b""
    finally:
        os.close(fd)


def _known_refs(layout: RepoLayout, sources: list[_Source]) -> frozenset[str]:
    known = {s.ref for s in sources if s.ref.startswith("refs/")}
    known.update(
        name for _p, name, _i in _scan_files(layout, os.path.join(layout.common_dir, "refs"), "refs/")
    )
    for line in _read_packed_refs(layout).splitlines():
        parts = line.split()
        if len(parts) == 2 and not line.startswith((b"#", b"^")):
            known.add(parts[1].decode(errors="replace"))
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


def _ingest_reflogs(
    store: IndexStore,
    layout: RepoLayout,
    report: SyncReport,
    read_cap: int = DEFAULT_MAX_READ_BYTES,
) -> None:
    sources = _reflog_sources(layout)
    stored = store.sources()
    current_keys = {s.key for s in sources}
    for key in stored.keys() - current_keys:
        store.delete_source(key)
        report.rebuilt_sources.append(key)
    known: frozenset[str] | None = None
    for source in sources:
        prev = stored.get(source.key)
        info = source.info
        if prev is not None and (prev.inode, prev.size, prev.mtime_ns) == (
            info.st_ino, info.st_size, info.st_mtime_ns,
        ):
            continue
        try:
            lines, state, rewritten = read_appended(
                Path(source.path), prev, key=source.key, max_bytes=read_cap
            )
        except OSError:
            continue
        rows: list[EventRow] = []
        if lines:
            if known is None:
                known = _known_refs(layout, sources)
            start = state.offset - sum(len(line) for line in lines)
            rows = _rows_for_lines(source, lines, start, shorten_ref(source.ref, known))
        if store.commit_source(prev, state, rows, replace=prev is None or rewritten):
            report.reflog_lines += len(lines)
            if rewritten:
                report.rebuilt_sources.append(source.key)


def _refs_fingerprint(layout: RepoLayout) -> str:
    common, git_dir = str(layout.common_dir), str(layout.git_dir)
    entries: list[tuple[str, os.stat_result | None]] = []
    singles = [os.path.join(common, "packed-refs"), os.path.join(common, "HEAD"), os.path.join(git_dir, "HEAD")]
    singles += [os.path.join(wt, "HEAD") for wt in _worktree_dirs(layout)]
    for path in dict.fromkeys(singles):
        try:
            entries.append((path, os.lstat(path)))
        except OSError:
            entries.append((path, None))
    entries += [
        (path, info) for path, _name, info in _scan_files(layout, os.path.join(common, "refs"))
    ]
    digest = hashlib.sha256()
    for path, info in sorted(entries, key=lambda item: item[0]):
        if info is None:
            digest.update(f"{path}\0missing\n".encode())
        else:
            digest.update(f"{path}\0{info.st_ino}\0{info.st_size}\0{info.st_mtime_ns}\n".encode())
    return digest.hexdigest()


# --- git-backed parts ---------------------------------------------------------


class SyncError(Exception):
    """A step of the sync could not complete; the index must not be advanced.

    Not an ``OSError``: the file walks catch those and carry on."""


async def _git(layout: RepoLayout, *args: str) -> bytes:
    """Run git for the index. A failure or timeout raises instead of reading
    as "no output", which would delete every indexed commit and branch."""
    result = await run_git(layout.worktree, list(args), max_output=_GIT_OUTPUT_BYTES)
    if result.returncode != 0:
        raise SyncError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def _commit_rows(events: list[dict], base: int) -> list[EventRow]:
    """Rows whose ``seq`` keeps git's output order (newest first) on equal
    timestamps; new commits sort above everything already indexed."""
    count = len(events)
    return [
        make_event_row(event, source="commits", seq=base + count - position)
        for position, event in enumerate(events)
    ]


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
                base = await asyncio.to_thread(store.max_seq, "commit")
                await asyncio.to_thread(store.upsert_events, _commit_rows(events, base))
            await asyncio.to_thread(store.delete_keys, "commit", removed)
            report.commits_added, report.commits_removed = len(added), len(removed)
            return
    raw = await _git(
        layout, "log", "--all", f"--max-count={MAX_INDEX_COMMITS}", "--date=iso-strict",
        f"--format={COMMIT_FORMAT}",
    )
    rows = _commit_rows(parse_commit_lines(raw, limit=MAX_INDEX_COMMITS), 0)
    await asyncio.to_thread(store.replace_type, "commit", rows)
    report.commits_full_reload = True
    report.commits_added = len(rows)


async def _sync_branches(store: IndexStore, layout: RepoLayout) -> None:
    raw = await _git(
        layout, "for-each-ref", f"--count={_MAX_EVENTS}", "refs/heads", f"--format={BRANCH_FORMAT}",
    )
    rows = [make_event_row(e, source="branches", seq=0) for e in parse_branch_lines(raw)]
    await asyncio.to_thread(store.replace_type, "branch", rows)


async def sync(
    store: IndexStore,
    layout: RepoLayout,
    *,
    max_events: int = 200_000,
    read_cap: int = DEFAULT_MAX_READ_BYTES,
) -> SyncReport:
    """Ingest whatever changed since the last sync. Callers serialize per repo."""
    report = SyncReport()
    report.cold = await asyncio.to_thread(store.get_meta, _REFS_META_KEY) is None
    await asyncio.to_thread(_ingest_reflogs, store, layout, report, read_cap)
    fingerprint = await asyncio.to_thread(_refs_fingerprint, layout)
    if fingerprint != await asyncio.to_thread(store.get_meta, _REFS_META_KEY):
        report.refs_changed = True
        await _sync_commits(store, layout, report)
        await _sync_branches(store, layout)
        await asyncio.to_thread(store.set_meta, _REFS_META_KEY, fingerprint)
    if report.reflog_lines or report.refs_changed:
        # COUNT(*) over the table is the costliest part of an idle sync; only
        # pay it when rows may have been added.
        await asyncio.to_thread(store.trim, max_events)
    return report
