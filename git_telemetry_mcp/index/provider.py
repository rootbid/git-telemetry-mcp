"""``TemporalProvider`` backed by the persistent index."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from git_telemetry_mcp.index.store import IndexStore
from git_telemetry_mcp.temporal import _MAX_EVENTS, GitTemporalProvider

__all__ = ["IndexedTemporalProvider", "is_corruption"]

_FAR_PAST = datetime(1970, 1, 1, tzinfo=UTC)
_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=UTC)


def is_corruption(exc: BaseException) -> bool:
    """True for a damaged database file, not for transient errors.

    ``OperationalError`` (a locked or busy database, a full disk) is a
    ``DatabaseError`` subclass but says nothing about the file's contents, so
    it must never cause the index to be deleted.
    """
    return type(exc) is sqlite3.DatabaseError


class IndexedTemporalProvider:
    """Answers chronology from an already-synced ``IndexStore``.

    Revision and ref lookups (``HEAD~3``, ``since v1.2``) are single cheap git
    calls and stay on the subprocess provider. A read that fails because the
    file is damaged is answered by git for this request, and ``on_corrupt``
    discards the file so the next request rebuilds it.
    """

    def __init__(
        self,
        repo_path: str,
        store: IndexStore,
        index_state: str,
        head_source: str | None = None,
        on_corrupt: Callable[[], None] | None = None,
    ) -> None:
        self.repo_path = repo_path
        # Reflog ordinals count this worktree's HEAD log only, like
        # GitTemporalProvider.ordinal; branch logs repeat the same movements.
        self._head_source = head_source
        self.index_state = index_state
        self._store = store
        self._on_corrupt = on_corrupt
        self._git = GitTemporalProvider(repo_path)

    def _failed(self, exc: sqlite3.DatabaseError) -> None:
        if not is_corruption(exc):
            raise exc
        self.index_state = "unavailable"
        if self._on_corrupt is not None:
            self._on_corrupt()

    async def events(self) -> list[dict[str, Any]]:
        events, _ = await self.events_between(_FAR_PAST, _FAR_FUTURE)
        return events

    async def events_between(
        self, since: datetime, until: datetime
    ) -> tuple[list[dict[str, Any]], bool]:
        try:
            return await asyncio.to_thread(self._store.window, since, until, _MAX_EVENTS)
        except sqlite3.DatabaseError as exc:
            self._failed(exc)
            return await self._git.events_between(since, until)

    async def ordinal(self, count: int, action: str) -> dict[str, Any] | None:
        try:
            if action == "commit":
                return await asyncio.to_thread(self._store.nth_commit, count)
            return await asyncio.to_thread(
                self._store.nth_reflog, action, count, self._head_source
            )
        except sqlite3.DatabaseError as exc:
            self._failed(exc)
            return await self._git.ordinal(count, action)

    async def revision_timestamp(self, revision: str) -> tuple[str, str] | None:
        return await self._git.revision_timestamp(revision)

    async def ref_timestamp(self, ref: str) -> tuple[str, str] | None:
        return await self._git.ref_timestamp(ref)
