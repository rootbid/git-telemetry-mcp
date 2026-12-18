"""File-watcher accelerator for the index.

While a watcher is healthy, registered, and has seen no relevant change since
the last sync, ``provider_for`` can skip the per-query stat walk. Correctness
never depends on it: inotify can overflow and some filesystems deliver no
events, so any doubt (not yet ready, crashed, stopped, too many directories)
makes ``clean()`` false and the normal sync runs.

Two things keep "clean" honest:

* A **generation counter**, not a dirty flag, records changes: a sync
  snapshots the generation before it reads the repository, and only that
  generation is marked synced, so a change that lands mid-sync is never lost.
* A **sentinel** of stat results for the files and directories nearly every
  change touches. Watch events arrive after a debounce delay; the sentinel
  catches a change made a moment ago that has not been reported yet.

Directories that appear later (``logs/``, ``refs/``, ``worktrees/`` or a new
worktree) are not covered by the watches made at start, so their creation
restarts the recursive watch.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable

from watchfiles import Change, awatch

from git_telemetry_mcp.index.sync import RepoLayout

__all__ = ["RepoWatcher"]

logger = logging.getLogger(__name__)

_DEBOUNCE_MS = 250
_READY_TIMEOUT_MS = 200
# Entries in the git dir roots whose change can alter reflogs, refs or the
# commit set (``rev-list --all`` includes every worktree HEAD).
_ROOT_NAMES = frozenset({"HEAD", "packed-refs", "logs", "refs", "worktrees"})
_STRUCTURAL_NAMES = frozenset({"logs", "refs", "worktrees"})
_DEFAULT_MAX_DIRS = 2000


def _max_dirs() -> int:
    try:
        return max(1, int(os.getenv("GIT_TELEMETRY_WATCH_MAX_DIRS", "")))
    except ValueError:
        return _DEFAULT_MAX_DIRS


def _count_dirs(roots: list[str], limit: int) -> int:
    """Directories under ``roots``, stopping once ``limit`` is exceeded."""
    count = 0
    stack = list(roots)
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        count += 1
                        if count > limit:
                            return count
                        stack.append(entry.path)
        except OSError:
            continue
    return count


class RepoWatcher:
    def __init__(
        self,
        layout: RepoLayout,
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._layout = layout
        self._on_change = on_change
        self._generation = 0
        self._synced_generation = -1
        self._synced_sentinel: tuple[object, ...] | None = None
        self._ready_streams: set[str] = set()
        self._stop = asyncio.Event()
        self._rewatch = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._prewarm: asyncio.Task[None] | None = None
        self._failed = False
        self._restarts = 0
        self._common = str(layout.common_dir)
        self._git_dir = str(layout.git_dir)
        self._root_paths = list(dict.fromkeys([self._common, self._git_dir]))

    # --- what to watch ---------------------------------------------------

    def _recursive_paths(self) -> list[str]:
        return [
            path
            for path in (
                os.path.join(self._common, "logs"),
                os.path.join(self._common, "refs"),
                os.path.join(self._common, "worktrees"),
            )
            if os.path.isdir(path) and not os.path.islink(path)
        ]

    @staticmethod
    def _relevant_recursive(_change: Change, path: str) -> bool:
        return not path.endswith(".lock")

    def _relevant_root(self, _change: Change, path: str) -> bool:
        if path.endswith(".lock"):
            return False
        parent, name = os.path.split(path)
        return name in _ROOT_NAMES and parent in self._root_paths

    def sentinel(self) -> tuple[object, ...]:
        """Stat results of the files and directories nearly every change touches."""
        c, g = self._common, self._git_dir
        paths = [
            os.path.join(c, "logs", "HEAD"),
            os.path.join(g, "logs", "HEAD"),
            os.path.join(c, "HEAD"),
            os.path.join(g, "HEAD"),
            os.path.join(c, "packed-refs"),
            os.path.join(c, "refs"),
            os.path.join(c, "refs", "heads"),
            os.path.join(c, "logs", "refs"),
            os.path.join(c, "logs", "refs", "heads"),
            os.path.join(c, "worktrees"),
        ]
        out: list[object] = []
        for path in dict.fromkeys(paths):
            try:
                info = os.lstat(path)
                out.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
            except OSError:
                out.append((path, None))
        return tuple(out)

    # --- state -------------------------------------------------------------

    @property
    def ready(self) -> bool:
        """Every stream has registered its watches (first yield seen)."""
        return len(self._ready_streams) == 2 and not self._failed

    @property
    def healthy(self) -> bool:
        return (
            not self._failed
            and not self._stop.is_set()
            and bool(self._tasks)
            and not any(task.done() for task in self._tasks)
        )

    def generation(self) -> int:
        return self._generation

    def mark_synced(
        self, generation: int, sentinel: tuple[object, ...] | None = None
    ) -> None:
        """Record that a sync which *started* at ``generation`` finished.

        ``sentinel`` is the snapshot taken before that sync began; without
        one the current state is used. Ignored unless the watcher is ready.
        """
        if self.ready:
            self._synced_generation = max(self._synced_generation, generation)
            self._synced_sentinel = sentinel if sentinel is not None else self.sentinel()

    def clean(self) -> bool:
        return (
            self.healthy
            and self.ready
            and self._synced_generation == self._generation
            and self._synced_sentinel == self.sentinel()
        )

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        recursive = self._recursive_paths()
        if not recursive or _count_dirs(recursive, _max_dirs()) > _max_dirs():
            # Nothing to watch yet, or a ref tree so wide that watching it
            # would use up the user's inotify watches: stay unhealthy so
            # every query runs the normal sync.
            self._failed = True
            return
        self._tasks = [
            asyncio.create_task(self._run_recursive()),
            asyncio.create_task(
                self._run("root", self._root_paths, False, self._relevant_root, self._stop)
            ),
        ]

    async def _run_recursive(self) -> None:
        """Watch ``logs/``, ``refs/`` and ``worktrees/``, rebuilding the watch
        set whenever one of them (or a new worktree) is created."""
        try:
            while not self._stop.is_set():
                paths = self._recursive_paths()
                if not paths or _count_dirs(paths, _max_dirs()) > _max_dirs():
                    self._failed = True
                    return
                self._rewatch.clear()
                stop = asyncio.Event()
                bridge = asyncio.create_task(self._bridge(stop))
                try:
                    await self._run("recursive", paths, True, self._relevant_recursive, stop)
                finally:
                    stop.set()
                    bridge.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await bridge
                if not self._rewatch.is_set():
                    return
                self._ready_streams.discard("recursive")
                self._restarts += 1
        except Exception as exc:  # noqa: BLE001 - a broken watcher only costs speed
            self._failed = True
            logger.warning("git-telemetry index watcher stopped: %s", type(exc).__name__)

    async def _bridge(self, stop: asyncio.Event) -> None:
        """Stop the current recursive stream on shutdown or a rewatch request."""
        while not (self._stop.is_set() or self._rewatch.is_set()):
            await asyncio.sleep(0.05)
        stop.set()

    async def _run(
        self,
        stream: str,
        paths: list[str],
        recursive: bool,
        relevant: Callable[[Change, str], bool],
        stop: asyncio.Event,
    ) -> None:
        try:
            async for changes in awatch(
                *paths,
                watch_filter=relevant,
                debounce=_DEBOUNCE_MS,
                step=50,
                stop_event=stop,
                rust_timeout=_READY_TIMEOUT_MS,
                yield_on_timeout=True,
                recursive=recursive,
                ignore_permission_denied=True,
            ):
                # The first yield, even an empty timeout one, proves the
                # watches are registered.
                first = stream not in self._ready_streams
                self._ready_streams.add(stream)
                if first and stream == "recursive" and self._restarts:
                    # Changes made before the rebuilt watches registered.
                    self._generation += 1
                    self._schedule_prewarm()
                if changes:
                    self._generation += 1
                    if stream == "root" and self._is_structural(changes):
                        self._rewatch.set()
                    self._schedule_prewarm()
        except Exception as exc:  # noqa: BLE001 - a broken watcher only costs speed
            self._failed = True
            logger.warning("git-telemetry index watcher stopped: %s", type(exc).__name__)

    @staticmethod
    def _is_structural(changes: set[tuple[Change, str]]) -> bool:
        return any(
            change in (Change.added, Change.deleted)
            and os.path.basename(path) in _STRUCTURAL_NAMES
            for change, path in changes
        )

    def _schedule_prewarm(self) -> None:
        if self._on_change is None or (self._prewarm is not None and not self._prewarm.done()):
            return
        self._prewarm = asyncio.create_task(self._run_prewarm())

    async def _run_prewarm(self) -> None:
        assert self._on_change is not None
        try:
            await self._on_change()
        except Exception as exc:  # noqa: BLE001 - the next query syncs anyway
            logger.debug("git-telemetry index prewarm failed: %s", exc)

    async def close(self) -> None:
        self._stop.set()
        tasks = [t for t in (*self._tasks, self._prewarm) if t is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._failed = True

    def close_nowait(self) -> None:
        """Stop without awaiting (sync callers such as ``registry.reset``)."""
        self._stop.set()
        self._failed = True
        for task in (*self._tasks, self._prewarm):
            if task is not None and not task.done():
                with contextlib.suppress(RuntimeError):
                    task.cancel()
