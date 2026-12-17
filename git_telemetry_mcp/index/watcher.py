"""File-watcher accelerator for the index.

While a watcher is healthy, registered, and has seen no relevant change since
the last sync, ``provider_for`` can skip the per-query stat walk entirely.
Correctness never depends on it: inotify can overflow and some filesystems
deliver no events, so any doubt (not yet ready, crashed, stopped) makes
``clean()`` false and the normal sync runs.

A generation counter, not a dirty flag, records changes: a sync snapshots
the generation before it reads the repository, and only that generation is
marked synced, so a change that lands mid-sync is never lost.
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
# Files in the git dir roots whose change can alter reflogs, refs or the
# commit set (``rev-list --all`` includes every worktree HEAD).
_ROOT_NAMES = frozenset({"HEAD", "packed-refs", "logs", "refs", "worktrees"})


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
        self._ready_streams: set[str] = set()
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._prewarm: asyncio.Task[None] | None = None
        self._failed = False
        self._recursive_paths, self._root_paths = self._paths()

    # --- what to watch ---------------------------------------------------

    def _paths(self) -> tuple[list[str], list[str]]:
        common, git_dir = str(self._layout.common_dir), str(self._layout.git_dir)
        recursive = [
            path
            for path in (
                os.path.join(common, "logs"),
                os.path.join(common, "refs"),
                os.path.join(common, "worktrees"),
            )
            if os.path.isdir(path) and not os.path.islink(path)
        ]
        roots = list(dict.fromkeys([common, git_dir]))
        return recursive, roots

    @staticmethod
    def _relevant_recursive(_change: Change, path: str) -> bool:
        return not path.endswith(".lock")

    def _relevant_root(self, _change: Change, path: str) -> bool:
        if path.endswith(".lock"):
            return False
        parent, name = os.path.split(path)
        return name in _ROOT_NAMES and parent in self._root_paths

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

    def mark_synced(self, generation: int) -> None:
        """Record that a sync which *started* at ``generation`` finished.

        Ignored unless the watcher was ready when called; callers should
        snapshot ``ready`` together with the generation before syncing.
        """
        if self.ready:
            self._synced_generation = max(self._synced_generation, generation)

    def clean(self) -> bool:
        return self.healthy and self.ready and self._synced_generation == self._generation

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if not self._recursive_paths:
            # No logs/ or refs/ to watch (a fresh or unusual repository):
            # stay unhealthy so every query runs the normal sync.
            self._failed = True
            return
        self._tasks = [
            asyncio.create_task(self._run("recursive", self._recursive_paths, True, self._relevant_recursive)),
            asyncio.create_task(self._run("root", self._root_paths, False, self._relevant_root)),
        ]

    async def _run(
        self,
        stream: str,
        paths: list[str],
        recursive: bool,
        relevant: Callable[[Change, str], bool],
    ) -> None:
        try:
            async for changes in awatch(
                *paths,
                watch_filter=relevant,
                debounce=_DEBOUNCE_MS,
                step=50,
                stop_event=self._stop,
                rust_timeout=_READY_TIMEOUT_MS,
                yield_on_timeout=True,
                recursive=recursive,
                ignore_permission_denied=True,
            ):
                # The first yield, even an empty timeout one, proves the
                # watches are registered.
                self._ready_streams.add(stream)
                if changes:
                    self._generation += 1
                    self._schedule_prewarm()
        except Exception as exc:  # noqa: BLE001 - a broken watcher only costs speed
            self._failed = True
            logger.warning("git-telemetry index watcher stopped: %s", type(exc).__name__)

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
